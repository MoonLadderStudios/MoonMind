"""Unit tests for Temporal execution lifecycle API endpoints."""

from __future__ import annotations

import asyncio
import base64
import copy
import hashlib
import json
import re
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterator
from unittest.mock import AsyncMock, Mock, call, patch
from uuid import NAMESPACE_URL, uuid4, uuid5

import pytest
from fastapi import FastAPI, HTTPException, Response
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker
from temporalio.api.enums.v1 import IndexedValueType
from temporalio.client import WorkflowExecutionStatus
from temporalio.service import RPCError, RPCStatusCode

from api_service.api.routers import executions as executions_module
from api_service.api.routers.executions import (
    _OPTIONAL_TEMPORAL_SEARCH_ATTRIBUTES_CACHE_TTL_SECONDS,
    _artifact_id_from_ref,
    _build_original_workflow_input_snapshot_payload,
    _build_recurring_target,
    _derive_task_title,
    _detect_optional_temporal_search_attributes,
    _execution_recurrence_provenance,
    _expand_goal_preset_for_workflow_submission,
    _get_service,
    _hydrate_related_run_metadata,
    _normalize_task_steps,
    _normalize_task_tool,
    _optional_temporal_search_attributes_cache,
    _resolve_recurring_runtime_metadata,
    _resolve_step_runtime_selections,
    _reuse_original_task_input_snapshot_from_source,
    _serialize_execution,
    _serialize_execution_list_item,
    _step_execution_detail_payload,
    _verified_output_branch,
    _workflow_input_snapshot_descriptor_from_record,
    get_temporal_client,
    get_temporal_client_adapter,
    merge_workflow_input,
    router,
)
from api_service.api.routers.executions import (
    update_execution as update_execution_route,
)
from api_service.api.schemas import CreateJobRequest
from api_service.auth_providers import (
    get_instance_access,
    get_instance_access_optional,
    instance_operator_principal,
)
from api_service.db.base import get_async_session
from api_service.db.models import (
    Base,
    ManagedAgentProviderProfile,
    MoonMindWorkflowState,
    ProviderProfileAuthState,
    ProviderProfileSlotLease,
    TemporalArtifact,
    TemporalArtifactEncryption,
    TemporalArtifactLink,
    TemporalArtifactRedactionLevel,
    TemporalArtifactRetentionClass,
    TemporalArtifactStatus,
    TemporalArtifactStorageBackend,
    TemporalArtifactUploadMode,
    TemporalExecutionCanonicalRecord,
    TemporalExecutionCloseStatus,
    TemporalExecutionRecord,
    TemporalWorkflowType,
)
from api_service.services.omnigent_execution_plan_service import (
    PersistedOmnigentExecutionPlan,
)
from api_service.services.recurring_workflows_service import (
    RecurringScheduleSyncPendingError,
    RecurringWorkflowCreateConflictError,
    RecurringWorkflowValidationError,
)
from api_service.services.settings_catalog import (
    SettingsCatalogService,
    WorkflowCreationDefaults,
)
from moonmind.config.settings import (
    FeatureFlagsSettings,
    TemporalDashboardSettings,
    settings,
)
from moonmind.omnigent.bridge_store import (
    BridgeChatBindingAmbiguousError,
    ChatBindingResolution,
)
from moonmind.schemas.agent_runtime_models import OmnigentExecutionPlanBinding
from moonmind.schemas.temporal_models import (
    ExecutionMergeAutomationResolverChildModel,
    ExecutionProgressModel,
    StepExecutionManifestModel,
    StepLedgerSnapshotModel,
    UpdateExecutionRequest,
)
from moonmind.security.execution_fanout_capabilities import (
    mint_execution_fanout_capability,
)
from moonmind.security.operator_admission import OperatorAdmission
from moonmind.security.resource_owner import OPERATOR_OWNER_ID
from moonmind.workflows.temporal import (
    TemporalExecutionCancelUndeliverableError,
    TemporalExecutionNotFoundError,
    TemporalExecutionRetryUnavailableError,
    TemporalExecutionTargetRunChangedError,
    TemporalExecutionValidationError,
)
from moonmind.workflows.temporal.artifacts import (
    ArtifactAccessContext,
    TemporalArtifactAuthorizationError,
    TemporalArtifactStateError,
)
from moonmind.workflows.temporal.client import WorkflowStartResult
from moonmind.workflows.temporal.publication_recovery import (
    publication_operation_key,
    publication_recovery_workflow_id,
)
from moonmind.workflows.temporal.title_search import (
    title_search_terms,
    title_trigrams,
    tokenize_title,
)
from moonmind.workflows.temporal.service import (
    ExecutionDependencySummary,
    TemporalExecutionRerunPlanError,
    TemporalExecutionRerunSkillSnapshotError,
    TemporalExecutionService,
)
from moonmind.workflows.temporal.artifacts import ArtifactTransactionOwnership
from tests.artifact_access import access_for_test

from tests.helpers.execution_api import (
    _QueryHandle,
    _build_execution_record,
    _empty_session_override,
    _override_query_client,
    _override_user_dependencies,
)

_TARGET_SEARCH_ATTRIBUTE_TYPE = int(IndexedValueType.INDEXED_VALUE_TYPE_KEYWORD_LIST)


def _compiled_plan_result(
    *,
    binding: OmnigentExecutionPlanBinding,
    artifact_refs: tuple[str, ...],
    resolved_skillset_ref: str,
    runtime_provider_rollout: dict[str, Any] | None = None,
) -> PersistedOmnigentExecutionPlan:
    # These router tests mock compilation, not its returned transport contract.
    # The envelope and in-process proof are not read by the create route.
    return PersistedOmnigentExecutionPlan(
        artifact_access=access_for_test("operator"),
        envelope=Mock(name="compiled_plan_envelope"),
        binding=binding,
        artifact_refs=artifact_refs,
        resolved_skillset_ref=resolved_skillset_ref,
        resolved_skillset_digest="sha256:" + "d" * 64,
        runtime_provider_rollout=runtime_provider_rollout,
    )


def _caller_owned_artifact_factory(service):
    def factory(_session, *, transaction_ownership):
        assert transaction_ownership is ArtifactTransactionOwnership.CALLER
        return service

    return factory


def test_deployment_skill_requirements_merge_into_canonical_capabilities() -> None:
    assert executions_module._merge_workflow_required_capabilities(
        ["Git", "execution.fanout"],
        {
            "batch-skill": {
                "required_capabilities": ["execution.fanout", "GH"]
            },
            "step-skill": {"required_capabilities": ["docker"]},
        },
    ) == ["git", "execution.fanout", "gh", "docker"]


def test_deployment_skill_requirements_reject_malformed_trusted_metadata() -> None:
    with pytest.raises(HTTPException, match="must be a JSON array of strings"):
        executions_module._merge_workflow_required_capabilities(
            [],
            {"batch-skill": {"required_capabilities": "execution.fanout"}},
        )


class _ScalarRows:
    def __init__(self, rows: list[object]) -> None:
        self._rows = rows

    def all(self) -> list[object]:
        return self._rows

    def first(self) -> object | None:
        return self._rows[0] if self._rows else None


class _ExecuteResult:
    def __init__(self, rows: list[object]) -> None:
        self._rows = rows

    def all(self) -> list[object]:
        return self._rows

    def scalars(self) -> _ScalarRows:
        return _ScalarRows(self._rows)

    def scalar_one_or_none(self) -> object | None:
        return self._rows[0] if self._rows else None


def test_remediation_submission_branch_validation_rejects_tampered_refs() -> None:
    with pytest.raises(HTTPException, match="not an allowed git branch"):
        executions_module._validate_remediation_branch_submission(
            task_payload={
                "remediation": {"target": {"workflowId": "mm:target"}}
            },
            git_payload={"startingBranch": "main..tampered"},
        )

    with pytest.raises(HTTPException, match="not an allowed git branch"):
        executions_module._validate_remediation_branch_submission(
            task_payload={
                "remediation": {
                    "target": {"workflowId": "mm:target"},
                    "checkpointBranchPolicy": {"gitWorkBranch": "main"},
                }
            },
            git_payload={"startingBranch": "main"},
        )


def test_remediation_submission_branch_validation_accepts_editable_safe_refs() -> None:
    executions_module._validate_remediation_branch_submission(
        task_payload={
            "remediation": {
                "target": {"workflowId": "mm:target"},
                "checkpointBranchPolicy": {
                    "gitWorkBranch": "remediation/mm-3623-fix"
                },
            }
        },
        git_payload={"startingBranch": "release/2026-Q3"},
    )


def test_remediation_approval_projection_disables_expired_request() -> None:
    projection = executions_module._remediation_approval_state_from_link(
        SimpleNamespace(
            approval_state={
                "requestId": "approval-expired",
                "status": "pending",
                "expiresAt": "2020-01-01T00:00:00+00:00",
            }
        ),
        authority_mode="approval_gated",
        status_value="awaiting_approval",
    )

    assert projection is not None
    assert projection.status == "expired"
    assert projection.decision == "expired"
    assert projection.canDecide is False


def test_remediation_approval_projection_enforces_reviewer_eligibility() -> None:
    link = SimpleNamespace(
        approval_state={
            "requestId": "approval-high-risk",
            "status": "pending",
            "reviewerRule": "high_risk_reviewer",
            "requestingActor": "requester@example.com",
        }
    )

    ordinary_projection = executions_module._remediation_approval_state_from_link(
        link,
        authority_mode="approval_gated",
        status_value="awaiting_approval",
        actor="owner@example.com",
        actor_can_approve_high_risk=False,
    )
    privileged_projection = executions_module._remediation_approval_state_from_link(
        link,
        authority_mode="approval_gated",
        status_value="awaiting_approval",
        actor="reviewer@example.com",
        actor_can_approve_high_risk=True,
    )
    requester_projection = executions_module._remediation_approval_state_from_link(
        link,
        authority_mode="approval_gated",
        status_value="awaiting_approval",
        actor="requester@example.com",
        actor_can_approve_high_risk=True,
    )

    assert ordinary_projection is not None
    assert ordinary_projection.canDecide is False
    assert privileged_projection is not None
    assert privileged_projection.canDecide is True
    assert requester_projection is not None
    assert requester_projection.canDecide is False


def test_authored_remediation_contract_preserves_follow_up_retrieval() -> None:
    contract = executions_module._authored_remediation_contract(
        {
            "followUpRetrieval": {
                "enabled": True,
                "budgetPreset": "balanced",
            }
        },
        {"remediation": {"authorityMode": "approval_gated"}},
    )

    assert contract["retrieval"] == {
        "rag": None,
        "followUpRetrieval": {
            "enabled": True,
            "budgetPreset": "balanced",
        },
    }


def test_context_evidence_projection_adds_per_class_freshness_and_degradation() -> None:
    projection = executions_module._context_evidence_availability_projection(
        [
            {"class": "stdout", "status": "available"},
            {
                "class": "diagnostics",
                "status": "missing",
                "fallback": "merged_logs",
            },
            {
                "class": "omnigent_capture",
                "status": "available",
                "bounded": False,
                "freshness": "provider_reported",
            },
        ],
        generated_at="2026-08-12T10:00:00Z",
    )

    assert projection[0] == {
        "class": "stdout",
        "status": "available",
        "bounded": True,
        "freshness": "source_reported",
        "observedAt": "2026-08-12T10:00:00Z",
    }
    assert projection[1]["degradedReason"] == "merged_logs"
    assert projection[2]["bounded"] is False
    assert projection[2]["freshness"] == "provider_reported"


@pytest.mark.asyncio
async def test_remediation_artifact_projection_is_bounded_redacted_and_linkable() -> None:
    created_at = datetime.now(UTC)
    artifact_link = SimpleNamespace(
        link_type="remediation.action_request",
        label="latest action request",
        created_at=created_at,
    )
    artifact = SimpleNamespace(
        artifact_id="art_action_request",
        status=TemporalArtifactStatus.COMPLETE,
        metadata_json={
            "actionKind": "execution.pause",
            "riskTier": "medium",
            "untrustedExtra": "excluded",
        },
        # SQLite commonly returns a naive timestamp. Projection comparison must
        # remain safe while the API emits the original persisted value.
        expires_at=(created_at + timedelta(hours=1)).replace(tzinfo=None),
    )
    session = AsyncMock()
    session.execute.return_value = SimpleNamespace(
        all=lambda: [(artifact_link, artifact)]
    )
    artifact_service = SimpleNamespace(
        read=AsyncMock(
            return_value=(
                artifact,
                json.dumps(
                    {
                        "actionKind": "execution.pause",
                        "password": "must-not-reach-the-browser",
                        "expectedState": "paused",
                    }
                ).encode("utf-8"),
            )
        )
    )
    link = SimpleNamespace(
        remediation_workflow_id="mm:remediation-artifact",
        remediation_run_id="run-remediation-artifact",
    )

    with patch.object(
        executions_module,
        "get_temporal_artifact_service",
        return_value=artifact_service,
    ):
        await executions_module._attach_remediation_artifact_projection(
            link,
            session=session,
            access=access_for_test("operator"),
        )

    assert link.lifecycle_artifacts == [
        {
            "artifactRef": "art_action_request",
            "artifactType": "remediation.action_request",
            "status": "complete",
            "label": "latest action request",
            "createdAt": created_at,
            "expiresAt": artifact.expires_at,
            "freshness": "current",
            "bounded": True,
            "metadata": {
                "actionKind": "execution.pause",
                "riskTier": "medium",
            },
        }
    ]
    assert link.latest_action_request["actionKind"] == "execution.pause"
    assert link.latest_action_request["expectedState"] == "paused"
    assert "must-not-reach-the-browser" not in json.dumps(link.latest_action_request)
    artifact_service.read.assert_awaited_once_with(
        artifact_id="art_action_request",
        access=access_for_test("operator"),
    )


@pytest.mark.asyncio
async def test_remediation_artifact_projection_keeps_metadata_when_body_is_unreadable() -> None:
    created_at = datetime.now(UTC)
    artifact_link = SimpleNamespace(
        link_type="remediation.summary",
        label="lifecycle summary",
        created_at=created_at,
    )
    artifact = SimpleNamespace(
        artifact_id="art_pending_summary",
        status=TemporalArtifactStatus.PENDING_UPLOAD,
        metadata_json={"phase": "verification"},
        expires_at=None,
    )
    session = AsyncMock()
    session.execute.return_value = SimpleNamespace(
        all=lambda: [(artifact_link, artifact)]
    )
    artifact_service = SimpleNamespace(
        read=AsyncMock(side_effect=TemporalArtifactStateError("artifact is not readable"))
    )
    link = SimpleNamespace(
        remediation_workflow_id="mm:remediation-artifact",
        remediation_run_id="run-remediation-artifact",
    )

    with patch.object(
        executions_module,
        "get_temporal_artifact_service",
        return_value=artifact_service,
    ):
        await executions_module._attach_remediation_artifact_projection(
            link,
            session=session,
            access=access_for_test("operator"),
        )

    assert link.lifecycle_artifacts == [
        {
            "artifactRef": "art_pending_summary",
            "artifactType": "remediation.summary",
            "status": "pending_upload",
            "label": "lifecycle summary",
            "createdAt": created_at,
            "expiresAt": None,
            "freshness": "durable",
            "bounded": True,
            "metadata": {"phase": "verification"},
        }
    ]
    assert not hasattr(link, "lifecycle_summary")


def _phase_11_manifest(**overrides: Any) -> StepExecutionManifestModel:
    now = datetime(2026, 6, 13, 12, 0, tzinfo=UTC)
    payload: dict[str, Any] = {
        "workflowId": "wf-phase-11",
        "runId": "run-phase-11",
        "logicalStepId": "implement",
        "executionOrdinal": 2,
        "stepExecutionId": "wf-phase-11:run-phase-11:implement:execution:2",
        "reason": "runtime_recovered",
        "status": "failed",
        "terminalDisposition": "retryable",
        "startedAt": now,
        "updatedAt": now,
        "context": {
            "contextBundleRef": "artifact://context/bundle",
            "retrievalManifestRef": "artifact://retrieval/manifest",
            "memoryManifestRef": "artifact://memory/manifest",
        },
        "workspace": {
            "checkpointBeforeRef": "artifact://checkpoint/before",
            "stateCheckpointRef": "artifact://checkpoint/state",
            "providerLeaseDiagnosticsRef": "artifact://diagnostics/provider-lease",
        },
        "checks": [
            {
                "kind": "implementation",
                "status": "passed",
                "verdict": "FULLY_IMPLEMENTED",
                "artifactRef": "artifact://checks/verify",
                "summary": "Gate passed.",
            }
        ],
        "sideEffects": {
            "summaryRef": "artifact://side-effects/summary",
            "status": "available",
            "summary": "Publish skipped.",
        },
        "outputs": {"summary": "Step failed after producing ref-only evidence."},
    }
    payload.update(overrides)
    return StepExecutionManifestModel.model_validate(payload)


def _artifact_session(rows: list[SimpleNamespace]) -> SimpleNamespace:
    """Shape-test storage with artifacts, native accounts and no shared configurations."""
    from api_service.db.models import OmnigentAgentProfile, SettingsOverride

    profiles = {
        f"test-{runtime}": ManagedAgentProviderProfile(
            profile_id=f"test-{runtime}",
            runtime_id=runtime,
            enabled=True,
            auth_state=ProviderProfileAuthState.CONNECTED,
            default_model=None,
            default_effort=None,
            default_model_tier=1,
        )
        for runtime in ("codex_cli", "claude_code")
    }

    async def execute(statement):
        entity = statement.column_descriptions[0].get("entity")
        if entity in {SettingsOverride, OmnigentAgentProfile}:
            return _ExecuteResult([])
        if entity is ManagedAgentProviderProfile:
            runtime = statement.compile().params.get("runtime_id_1")
            return _ExecuteResult(
                [profile for profile in profiles.values() if profile.runtime_id == runtime]
            )
        return _ExecuteResult(rows)

    async def get(model, key):
        return profiles.get(key) if model is ManagedAgentProviderProfile else None

    return SimpleNamespace(
        execute=AsyncMock(side_effect=execute),
        get=AsyncMock(side_effect=get),
        rollback=AsyncMock(),
    )


class _SnapshotReuseSession:
    def __init__(
        self,
        *,
        canonical: TemporalExecutionCanonicalRecord | None = None,
        projection: TemporalExecutionRecord | None = None,
        existing_link: object | None = None,
    ) -> None:
        self._canonical = canonical
        self._projection = projection
        self._existing_link = existing_link
        self.added: list[object] = []

        # Like an identity map, reads return the stored row instances, so the
        # shared mutator updates the same records the caller holds. A missing
        # projection is genuinely absent and the mutator repairs it.
        async def _model_aware_get(model: object, pk: object, **kwargs: object) -> object:
            if model is TemporalExecutionCanonicalRecord:
                return self._canonical
            if model is TemporalExecutionRecord:
                return self._projection
            return None

        self.get = AsyncMock(side_effect=_model_aware_get)
        # mutate_execution_projection flushes caller writes before its locked
        # canonical+projection reads and repairs a missing projection inside
        # a nested savepoint; the double honors that session contract.
        self.flush = AsyncMock()

    @asynccontextmanager
    async def begin_nested(self) -> Iterator[object]:
        yield self

    async def execute(self, _statement: object) -> _ExecuteResult:
        rows = [self._existing_link] if self._existing_link is not None else []
        return _ExecuteResult(rows)

    def add(self, value: object) -> None:
        self.added.append(value)

    def __contains__(self, value: object) -> bool:
        return value in (self._canonical, self._projection, *self.added)


def _completed_attachment_artifact(
    artifact_id: str,
    *,
    content_type: str = "image/png",
    size_bytes: int = 10,
    created_by_principal: str | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        artifact_id=artifact_id,
        status=TemporalArtifactStatus.COMPLETE,
        content_type=content_type,
        size_bytes=size_bytes,
        created_by_principal=created_by_principal,
    )


def test_verified_output_branch_projects_terminal_checkpoint_evidence() -> None:
    result = _verified_output_branch({
        "publish": {"status": "failed"},
        "publishContext": {
            "terminalPublication": {
                "intent": "terminal_checkpoint",
                "status": "pushed",
                "branchName": "mm/run/workflow/cp-123/terminal-recovered-work",
                "headSha": "abc123",
                "baseBranch": "main",
                "remoteVerified": True,
            }
        },
    })
    assert result == {
        "name": "mm/run/workflow/cp-123/terminal-recovered-work",
        "headSha": "abc123",
        "baseBranch": "main",
        "intent": "terminal_checkpoint",
        "status": "pushed",
    }


def test_verified_output_branch_rejects_unverified_claim() -> None:
    assert _verified_output_branch({
        "publishContext": {
            "terminalPublication": {
                "status": "pushed",
                "branchName": "mm/unverified",
                "remoteVerified": False,
            }
        }
    }) is None


def test_verified_output_branch_coerces_unknown_intent() -> None:
    result = _verified_output_branch({
        "publishContext": {
            "terminalPublication": {
                "intent": "future_intent",
                "status": "pushed",
                "branchName": "mm/recovered",
                "remoteVerified": True,
            }
        }
    })

    assert result is not None
    assert result["intent"] == "normal"


def test_mm_1129_derive_task_title_synthesizes_issue_title_from_instructions() -> None:
    title = _derive_task_title(
        {
            "instructions": (
                "Implement this Jira issue:\n"
                "MM-1129 titles should include description text while title "
                "length remains available."
            )
        }
    )

    assert (
        title
        == "Implement this Jira issue: MM-1129 titles should include description "
        "text while title length remains available."
    )


def test_mm_1129_derive_task_title_bounds_instruction_fallback() -> None:
    title = _derive_task_title(
        {
            "instructions": (
                "Implement this Jira issue "
                + " ".join(f"token {index}" for index in range(1000))
            )
        }
    )

    assert title is not None
    assert len(title) == 150
    assert "token-999" not in title


def test_derive_task_title_enriches_generated_preset_label() -> None:
    title = _derive_task_title(
        {
            "title": "GitHub Issue Implement",
            "taskTemplate": {"slug": "github-issue-implement"},
            "inputs": {
                "github_issue": {
                    "repository": "MoonLadderStudios/MoonMind",
                    "number": 3143,
                    "title": "Improve generated workflow titles",
                }
            },
        }
    )

    assert title == (
        "GitHub Issue Implement: MoonLadderStudios/MoonMind#3143 — "
        "Improve generated workflow titles"
    )


def test_derive_task_title_preserves_explicit_instruction_only_title() -> None:
    title = _derive_task_title(
        {
            "title": "My custom title",
            "instructions": "Do the work",
        }
    )

    assert title == "My custom title"


def test_step_execution_detail_payload_exposes_phase_11_ref_only_evidence_summary() -> None:
    payload = _step_execution_detail_payload(
        _phase_11_manifest(),
        manifest_artifact_ref="artifact://manifest/implement-2",
    )

    evidence = payload["stepEvidence"]

    assert evidence["logicalStepId"] == "implement"
    assert evidence["checkpointRefsByBoundary"]["before_execution"] == {
        "category": "checkpoint",
        "status": "available",
        "artifactRef": "artifact://checkpoint/before",
        "boundary": "before_execution",
        "reasonCode": None,
        "label": "Before execution checkpoint",
        "summary": None,
    }
    assert evidence["contextBundleRef"]["artifactRef"] == "artifact://context/bundle"
    assert evidence["retrievalManifestRef"]["status"] == "available"
    assert evidence["memoryManifestRef"]["artifactRef"] == "artifact://memory/manifest"
    assert evidence["gateSummary"]["verdict"] == "FULLY_IMPLEMENTED"
    assert evidence["terminalDisposition"] == "retryable"
    assert evidence["sideEffectSummary"]["artifactRefs"] == {
        "summaryRef": "artifact://side-effects/summary"
    }
    assert evidence["diagnosticRefs"][0]["kind"] == "provider_lease"

    rendered = json.dumps(payload, default=str)
    for forbidden in (
        "diff --git",
        "raw stdout",
        "raw stderr",
        "providerPayload",
        "token=secret",
        "raw verification report",
        "checkpoint archive content",
    ):
        assert forbidden not in rendered


def test_step_execution_detail_payload_exposes_typed_recovery_eligibility() -> None:
    eligible = _step_execution_detail_payload(
        _phase_11_manifest(),
        manifest_artifact_ref="artifact://manifest/implement-2",
    )["recoveryEligibility"]

    assert eligible["eligible"] is False
    assert eligible["defaultAction"] == "full_retry"
    assert eligible["checkpointRef"] == "artifact://checkpoint/before"
    assert eligible["checkpointBoundary"] == "before_execution"
    assert eligible["operatorGuidance"] == "full_retry"
    assert eligible["disabledReasonCode"] == "CHECKPOINT_CAPABILITY_SNAPSHOT_MISSING"

    ineligible = _step_execution_detail_payload(
        _phase_11_manifest(workspace={"stateCheckpointRef": "artifact://checkpoint/state"}),
        manifest_artifact_ref="artifact://manifest/implement-2",
    )["recoveryEligibility"]

    assert ineligible["eligible"] is False
    assert ineligible["defaultAction"] == "full_retry"
    assert ineligible["disabledReasonCode"] == "CHECKPOINT_ARTIFACT_INVALID"
    assert ineligible["evidence"][0]["status"] == "missing"


def test_step_execution_detail_payload_tolerates_nullable_manifest_sections() -> None:
    payload = _step_execution_detail_payload(
        _phase_11_manifest(
            workspace=None,
            execution=None,
            outputs=None,
            sideEffects=None,
            checks=None,
        ),
        manifest_artifact_ref="artifact://manifest/implement-2",
    )

    assert payload["stepEvidence"]["checkpointRefsByBoundary"] == {}
    assert payload["stepEvidence"]["sideEffectSummary"] is None
    assert payload["stepEvidence"]["diagnosticRefs"] == []
    assert payload["recoveryEligibility"]["eligible"] is False
    assert (
        payload["recoveryEligibility"]["disabledReasonCode"]
        == "CHECKPOINT_ARTIFACT_INVALID"
    )


def test_step_execution_detail_payload_exposes_environment_fix_guidance() -> None:
    payload = _step_execution_detail_payload(
        _phase_11_manifest(
            status="blocked",
            terminalDisposition="blocked",
            workspace={
                "providerLeaseDiagnosticsRef": "artifact://diagnostics/provider-lease",
                "sidecarDiagnosticsRef": "artifact://diagnostics/sidecar",
                "ghcrDiagnosticsRef": "artifact://diagnostics/ghcr",
                "preflightDiagnosticsRef": "artifact://diagnostics/preflight",
            },
            outputs={"summary": "Environment setup failed."},
        ),
        manifest_artifact_ref="artifact://manifest/implement-2",
    )

    recovery = payload["recoveryEligibility"]
    diagnostic_kinds = {
        item["kind"] for item in payload["stepEvidence"]["diagnosticRefs"]
    }

    assert recovery["eligible"] is False
    assert recovery["defaultAction"] == "fix_environment"
    assert recovery["disabledReasonCode"] == "environment_invalid"
    assert recovery["operatorGuidance"] == "fix_environment"
    assert diagnostic_kinds == {"provider_lease", "sidecar", "ghcr", "preflight"}
    assert "source-code" not in json.dumps(payload, default=str).lower()


def test_mm842_task_steps_accept_ordered_steps_without_graph_metadata() -> None:
    task_payload = {
        "steps": [
            {"id": "plan", "instructions": "Plan the work."},
            {"id": "implement", "instructions": "Implement the work."},
        ]
    }

    steps = _normalize_task_steps(task_payload)

    assert [step["id"] for step in steps] == ["plan", "implement"]
    assert all("dependsOn" not in step for step in steps)
    assert all("depends_on" not in step for step in steps)
    assert all("dependencies" not in step for step in steps)


def test_task_skill_normalization_preserves_input_contract_metadata() -> None:
    task_payload = {
        "steps": [
            {
                "id": "validate",
                "skill": {
                    "id": "schema.skill",
                    "inputs": {"repository": "MoonLadderStudios/MoonMind"},
                    "inputSchema": {
                        "type": "object",
                        "properties": {"repository": {"type": "string"}},
                    },
                    "uiSchema": {
                        "repository": {"widget": "github.repository-picker"},
                    },
                    "defaults": {"branch": "main"},
                    "inputContractDigest": "sha256:contract",
                    "contentDigest": "sha256:content",
                    "contentRef": "artifact:skill-contract",
                },
            }
        ]
    }

    steps = _normalize_task_steps(task_payload)

    skill = steps[0]["skill"]
    assert skill["inputs"] == {"repository": "MoonLadderStudios/MoonMind"}
    assert skill["inputSchema"]["properties"]["repository"]["type"] == "string"
    assert skill["uiSchema"]["repository"]["widget"] == "github.repository-picker"
    assert skill["defaults"] == {"branch": "main"}
    assert skill["inputContractDigest"] == "sha256:contract"
    assert skill["contentDigest"] == "sha256:content"
    assert skill["contentRef"] == "artifact:skill-contract"


def test_task_tool_normalization_preserves_skill_input_contract_metadata() -> None:
    normalized = _normalize_task_tool(
        {
            "skill": {
                "id": "schema.skill",
                "inputs": {"issue": "MM-1057"},
                "inputSchema": {
                    "type": "object",
                    "properties": {"issue": {"type": "string"}},
                },
                "uiSchema": {"issue": {"widget": "jira.issue-picker"}},
                "defaults": {"repository": "MoonLadderStudios/MoonMind"},
                "inputContractDigest": "sha256:contract",
                "contentDigest": "sha256:content",
                "contentRef": "artifact:skill-contract",
            },
        }
    )

    assert normalized == {
        "type": "skill",
        "name": "schema.skill",
        "inputs": {"issue": "MM-1057"},
        "inputSchema": {
            "type": "object",
            "properties": {"issue": {"type": "string"}},
        },
        "uiSchema": {"issue": {"widget": "jira.issue-picker"}},
        "defaults": {"repository": "MoonLadderStudios/MoonMind"},
        "inputContractDigest": "sha256:contract",
        "contentDigest": "sha256:content",
        "contentRef": "artifact:skill-contract",
    }


@pytest.mark.parametrize("field_name", ["dependsOn", "depends_on", "dependencies"])
def test_mm842_task_steps_reject_non_empty_step_graph_metadata(field_name: str) -> None:
    with pytest.raises(HTTPException) as exc_info:
        _normalize_task_steps(
            {
                "steps": [
                    {"id": "plan", "instructions": "Plan."},
                    {
                        "id": "implement",
                        "instructions": "Implement.",
                        field_name: ["plan"],
                    },
                ]
            }
        )

    detail = exc_info.value.detail
    assert detail["code"] == "invalid_execution_request"
    assert f"payload.workflow.steps[1].{field_name}" in detail["message"]
    assert "ordered by their steps[] position" in detail["message"]


@pytest.mark.parametrize("field_name", ["dependsOn", "depends_on", "dependencies"])
def test_mm842_task_steps_strip_empty_step_graph_metadata(field_name: str) -> None:
    task_payload = {
        "steps": [
            {
                "id": "plan",
                "instructions": "Plan.",
                field_name: [],
            }
        ]
    }

    steps = _normalize_task_steps(task_payload)

    assert field_name not in steps[0]
    assert "dependsOn" not in steps[0]
    assert "depends_on" not in steps[0]
    assert "dependencies" not in steps[0]


def test_mm842_task_steps_reject_non_empty_active_edges() -> None:
    with pytest.raises(HTTPException) as exc_info:
        _normalize_task_steps(
            {
                "steps": [{"id": "plan", "instructions": "Plan."}],
                "edges": [{"from": "plan", "to": "implement"}],
            }
        )

    detail = exc_info.value.detail
    assert detail["code"] == "invalid_execution_request"
    assert "payload.workflow.edges" in detail["message"]
    assert "ordered by their steps[] position" in detail["message"]


def test_mm842_task_steps_strip_empty_active_edges() -> None:
    task_payload = {
        "steps": [{"id": "plan", "instructions": "Plan."}],
        "edges": [],
    }

    _normalize_task_steps(task_payload)

    assert "edges" not in task_payload


@pytest.mark.asyncio
async def test_task_step_runtime_selection_is_normalized_and_resolved() -> None:
    steps = _normalize_task_steps(
        {
            "steps": [
                {
                    "id": "review",
                    "instructions": "Review with a step model.",
                    "runtime": {
                        "mode": "claude_code",
                        "model": "gemini-step-model",
                        "effort": "low",
                    },
                }
            ]
        }
    )

    await _resolve_step_runtime_selections(
        steps=steps,
        task_runtime={"mode": "codex_cli", "effort": "high"},
        task_target_runtime="codex_cli",
        task_profile_id=None,
        session=None,
    )

    assert steps[0]["runtime"] == {
        "mode": "claude_code",
        "model": "gemini-step-model",
        "effort": "low",
        "requestedModel": "gemini-step-model",
        "resolvedModel": "gemini-step-model",
        "resolvedEffort": "low",
        "modelSource": "task_override",
    }


def test_task_step_runtime_preserves_omnigent_selection() -> None:
    steps = _normalize_task_steps(
        {
            "steps": [
                {
                    "id": "implement",
                    "runtime": {
                        "mode": "omnigent",
                        "omnigent": {
                            "executionTargetRef": "omnigent-codex@1",
                            "launchPolicyRef": "codex-on-demand@1",
                        },
                    },
                }
            ]
        }
    )

    assert steps[0]["runtime"]["omnigent"] == {
        "executionTargetRef": "omnigent-codex@1",
        "launchPolicyRef": "codex-on-demand@1",
    }


@pytest.mark.asyncio
async def test_step_runtime_inherits_task_profile_default_model() -> None:
    steps = _normalize_task_steps(
        {
            "steps": [
                {
                    "id": "implement",
                    "instructions": "Implement using inherited profile defaults.",
                    "runtime": {"effort": "low"},
                }
            ]
        }
    )
    session = SimpleNamespace(
        get=AsyncMock(
            return_value=SimpleNamespace(
                runtime_id="codex_cli", default_model="codex-profile-default"
            )
        )
    )

    await _resolve_step_runtime_selections(
        steps=steps,
        task_runtime={"mode": "codex_cli", "effort": "high"},
        task_target_runtime="codex_cli",
        task_profile_id="profile-codex",
        session=session,
    )

    assert steps[0]["runtime"] == {
        "effort": "low",
        "mode": "codex_cli",
        "resolvedModel": "codex-profile-default",
        "resolvedEffort": "low",
        "modelSource": "provider_profile_default",
        "inheritedProfileId": "profile-codex",
    }


@pytest.mark.asyncio
async def test_step_runtime_normalizes_explicit_profile_without_session() -> None:
    steps = _normalize_task_steps(
        {
            "steps": [
                {
                    "id": "review",
                    "instructions": "Review with a profile ref in a unit test.",
                    "runtime": {
                        "mode": "claude_code",
                        "profileId": "profile-gemini",
                    },
                }
            ]
        }
    )

    await _resolve_step_runtime_selections(
        steps=steps,
        task_runtime=None,
        task_target_runtime="codex_cli",
        task_profile_id=None,
        session=None,
    )

    assert steps[0]["runtime"]["mode"] == "claude_code"
    assert steps[0]["runtime"]["profileId"] == "profile-gemini"
    assert steps[0]["runtime"]["providerProfile"] == "profile-gemini"


def _mm639_authored_task_payload() -> dict[str, Any]:
    return {
        "title": "MM-639 durable snapshot",
        "instructions": "Preserve the original authored task input for MM-639.",
        "inputAttachments": [
            {
                "artifactId": "art-objective",
                "filename": "objective.png",
                "contentType": "image/png",
                "sizeBytes": 123,
            }
        ],
        "runtime": {
            "mode": "codex_cli",
            "model": "gpt-5.4",
            "effort": "medium",
            "profileId": "profile-codex",
        },
        "publish": {"mode": "pr", "mergeAutomation": {"enabled": True}},
        "git": {
            "repository": "MoonLadderStudios/MoonMind",
            "branch": "feature/mm-639",
        },
        "dependencies": ["MM-638"],
        "appliedStepTemplates": [
            {
                "slug": "jira-orchestrate",
                "version": "1",
                "inputs": {"issueKey": "MM-639"},
                "stepIds": ["step-1", "step-2"],
                "composition": {
                    "slug": "jira-orchestrate",
                    "includes": [
                        {"slug": "jira-fetch", "version": "1"},
                    ],
                },
            }
        ],
        "authoredPresets": [
            {
                "presetSlug": "jira-orchestrate",
                "presetDigest": "digest-1",
                "inputBindings": {"issueKey": "MM-639"},
            }
        ],
        "steps": [
            {
                "id": "step-1",
                "title": "Fetch issue",
                "instructions": "Fetch Jira issue MM-639.",
                "dependsOn": [],
                "templateStepId": "tpl:jira-orchestrate:fetch",
                "presetProvenance": {
                    "presetSlug": "jira-orchestrate",
                    "presetDigest": "digest-1",
                },
            },
            {
                "id": "step-2",
                "title": "Implement",
                "instructions": "Implement MM-639.",
                "dependsOn": ["step-1"],
                "inputAttachments": [
                    {
                        "artifactId": "art-step",
                        "filename": "step.png",
                        "contentType": "image/png",
                        "sizeBytes": 456,
                    }
                ],
                "presetProvenance": {
                    "presetSlug": "jira-orchestrate",
                    "presetDigest": "digest-1",
                    "sourceStepId": "tpl:jira-orchestrate:implement",
                },
                "detachedFromPreset": True,
            },
        ],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("owner_id", ["system", uuid4()])
async def test_goal_preset_submission_expands_before_planner(
    tmp_path, owner_id
) -> None:
    db_url = f"sqlite+aiosqlite:///{tmp_path}/goal_preset_submission.db"
    engine = create_async_engine(db_url, future=True)
    session_factory = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    try:
        async with session_factory() as session:
            task_payload = {
                "title": "MM-747 goal",
                "goal": "Complete Jira issue MM-747 using preset scheduling.",
            }
            await _expand_goal_preset_for_workflow_submission(
                task_payload=task_payload,
                request_payload={
                    "repository": "MoonLadderStudios/MoonMind",
                    "targetRuntime": "codex_cli",
                },
                session=session,
                user=SimpleNamespace(id=owner_id, is_superuser=False),
            )
    finally:
        await engine.dispose()

    assert task_payload["taskTemplate"] == {
        "slug": "jira-implement",
        "presetDigest": task_payload["appliedStepTemplates"][0]["presetDigest"],
    }
    assert task_payload["inputs"]["jira_issue_key"] == "MM-747"
    assert task_payload["presetSchedule"]["presetSlug"] == "jira-implement"
    assert task_payload["steps"][0]["title"] == "Load Jira preset brief"
    assert task_payload["steps"][1]["title"] == "Assess existing implementation state"
    assert task_payload["appliedStepTemplates"][0]["slug"] == "jira-implement"


@pytest.mark.asyncio
async def test_general_goal_submission_runs_the_goal_as_instructions() -> None:
    task_payload = {
        "title": "Create dropdown",
        "goal": "Add a repository dropdown to Create.",
    }

    await _expand_goal_preset_for_workflow_submission(
        task_payload=task_payload,
        request_payload={"repository": "MoonLadderStudios/MoonMind"},
        session=object(),
        user=SimpleNamespace(id=uuid4(), is_superuser=False),
    )

    assert task_payload == {
        "title": "Create dropdown",
        "goal": "Add a repository dropdown to Create.",
        "instructions": "Add a repository dropdown to Create.",
    }


@pytest.mark.asyncio
async def test_general_goal_submission_carries_the_goal_with_explicit_instructions() -> None:
    task_payload = {
        "goal": "Add a repository dropdown to Create.",
        "instructions": "Follow docs/UI/CreatePage.md.",
    }

    await _expand_goal_preset_for_workflow_submission(
        task_payload=task_payload,
        request_payload={},
        session=object(),
        user=SimpleNamespace(id=uuid4(), is_superuser=False),
    )

    # The planner reads only instructions, so the goal must travel with them.
    assert task_payload["instructions"] == (
        "Add a repository dropdown to Create.\n\nFollow docs/UI/CreatePage.md."
    )
    assert "taskTemplate" not in task_payload


@pytest.mark.asyncio
async def test_security_plan_goal_expands_the_plan_preset_with_stated_inputs(
    tmp_path,
) -> None:
    """#5431: a goal naming a security plan reaches the plan, not implementation."""
    db_url = f"sqlite+aiosqlite:///{tmp_path}/security_plan_goal.db"
    engine = create_async_engine(db_url, future=True)
    session_factory = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    try:
        async with session_factory() as session:
            task_payload = {
                "goal": "Security plan for the shop application against ISO 27001.",
            }
            await _expand_goal_preset_for_workflow_submission(
                task_payload=task_payload,
                request_payload={
                    "repository": "MoonLadderStudios/MoonMind",
                    "targetRuntime": "codex_cli",
                },
                session=session,
                user=SimpleNamespace(id="system", is_superuser=False),
            )
    finally:
        await engine.dispose()

    assert task_payload["presetSchedule"]["presetSlug"] == "security-plan"
    assert task_payload["inputs"] == {
        "subject_type": "application",
        "standards": [{"id": "iso-27001-readiness", "edition": "2022+Amd1:2024"}],
    }
    tools = [step.get("tool", {}).get("id") for step in task_payload["steps"]]
    assert tools == ["security.plan", None, "security.plan"]
    assert task_payload["steps"][1]["skill"]["id"] == "security-review"
    assert task_payload["publish"] == {"mode": "none"}


@pytest.mark.asyncio
@pytest.mark.parametrize("owner_id", ["system", uuid4()])
async def test_explicit_github_issue_template_expands_before_planner(
    tmp_path, owner_id
) -> None:
    db_url = f"sqlite+aiosqlite:///{tmp_path}/explicit_github_preset.db"
    engine = create_async_engine(db_url, future=True)
    session_factory = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    try:
        async with session_factory() as session:
            task_payload = {
                "title": "Implement GitHub issue",
                "instructions": (
                    "Implement GitHub issue MoonLadderStudios/MoonMind#3143."
                ),
                "taskTemplate": {
                    "slug": "github-issue-implement",
                },
                "inputs": {
                    "github_issue": {
                        "repository": "MoonLadderStudios/MoonMind",
                        "number": 3143,
                    },
                    "run_verify": True,
                },
            }
            await _expand_goal_preset_for_workflow_submission(
                task_payload=task_payload,
                request_payload={
                    "repository": "MoonLadderStudios/MoonMind",
                    "targetRuntime": "codex_cli",
                },
                session=session,
                user=SimpleNamespace(id=owner_id, is_superuser=False),
            )
    finally:
        await engine.dispose()

    assert len(task_payload["steps"]) == 9
    assert task_payload["steps"][0]["tool"]["id"] == (
        "github.load_issue_preset_brief"
    )
    assert task_payload["steps"][-1]["tool"]["id"] == (
        "github.update_issue_status"
    )
    assert task_payload["appliedStepTemplates"][0]["slug"] == (
        "github-issue-implement"
    )
    assert "Closes MoonLadderStudios/MoonMind#3143" in task_payload["steps"][-2][
        "instructions"
    ]


@pytest.mark.asyncio
async def test_explicit_template_rejects_unconverted_personal_scope() -> None:
    owner_id = uuid4()
    caller_id = uuid4()
    task_payload = {
        "taskTemplate": {
            "slug": "private-preset",
            "scope": "personal",
            "scopeRef": str(owner_id),
        }
    }

    with pytest.raises(HTTPException) as exc_info:
        await _expand_goal_preset_for_workflow_submission(
            task_payload=task_payload,
            request_payload={},
            session=object(),
            user=SimpleNamespace(id=caller_id, is_superuser=False),
        )

    assert exc_info.value.status_code == 422
    assert exc_info.value.detail["code"] == "invalid_execution_request"
    assert "reapply the preset" in exc_info.value.detail["message"]


@pytest.mark.asyncio
async def test_explicit_template_maps_missing_preset_to_not_found(tmp_path) -> None:
    db_url = f"sqlite+aiosqlite:///{tmp_path}/missing_explicit_preset.db"
    engine = create_async_engine(db_url, future=True)
    session_factory = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    try:
        async with session_factory() as session:
            with pytest.raises(HTTPException) as exc_info:
                await _expand_goal_preset_for_workflow_submission(
                    task_payload={
                        "taskTemplate": {
                            "slug": "missing-explicit-preset",
                        }
                    },
                    request_payload={},
                    session=session,
                    user=SimpleNamespace(id=uuid4(), is_superuser=False),
                )
            with pytest.raises(HTTPException) as validation_exc_info:
                await _expand_goal_preset_for_workflow_submission(
                    task_payload={
                        "taskTemplate": {
                            "slug": "github-issue-implement",
                        },
                        "inputs": {},
                    },
                    request_payload={},
                    session=session,
                    user=SimpleNamespace(id=uuid4(), is_superuser=False),
                )
    finally:
        await engine.dispose()

    assert exc_info.value.status_code == 404
    assert exc_info.value.detail["code"] == "template_not_found"
    assert validation_exc_info.value.status_code == 422


@pytest.mark.asyncio
async def test_explicit_template_preserves_branch_and_checkpoint_overrides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    class FakePresetCatalogService:
        def __init__(self, session: Any) -> None:
            self.session = session

        async def expand_template(self, **kwargs: Any) -> dict[str, Any]:
            captured.update(kwargs)
            return {
                "steps": [{"id": "step-1", "title": "Run", "instructions": "Run"}],
                "appliedTemplate": {
                    "slug": kwargs["slug"],
                    "inputs": kwargs["inputs"],
                    "stepIds": ["step-1"],
                    "appliedAt": "2026-07-12T00:00:00+00:00",
                },
                "checkpointBranching": {"enabled": True},
            }

    monkeypatch.setattr(
        "api_service.services.presets.catalog.PresetCatalogService",
        FakePresetCatalogService,
    )
    task_payload = {
        "taskTemplate": {"slug": "branch-aware"},
        "git": {"branch": "release/next"},
        "checkpointBranching": {"enabled": False},
    }

    await _expand_goal_preset_for_workflow_submission(
        task_payload=task_payload,
        request_payload={"repository": "MoonLadderStudios/MoonMind"},
        session=object(),
        user=SimpleNamespace(id=uuid4(), is_superuser=False),
    )

    assert captured["context"]["branch"] == "release/next"
    assert task_payload["checkpointBranching"] == {"enabled": False}


@pytest.mark.asyncio
async def test_goal_preset_submission_uses_default_runtime_for_composite_context(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings.workflow, "default_runtime", "claude_code")
    db_url = f"sqlite+aiosqlite:///{tmp_path}/goal_preset_default_runtime.db"
    engine = create_async_engine(db_url, future=True)
    session_factory = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    try:
        async with session_factory() as session:
            task_payload = {
                "title": "Break down feature",
                "goal": "Split docs/Design.md into Jira stories.",
            }
            await _expand_goal_preset_for_workflow_submission(
                task_payload=task_payload,
                request_payload={
                    "repository": {
                        "provider": "git",
                        "connectionRef": "repository-connection:git-default",
                        "repository": {"name": "MoonLadderStudios/MoonMind"},
                        "branch": {"name": "main"},
                    }
                },
                session=session,
                user=SimpleNamespace(id=uuid4(), is_superuser=False),
            )
    finally:
        await engine.dispose()

    downstream_task = task_payload["steps"][3]["jiraOrchestration"]["task"]
    assert task_payload["presetSchedule"]["presetSlug"] == "jira-breakdown-implement"
    assert downstream_task["repository"] == "MoonLadderStudios/MoonMind"
    assert downstream_task["runtime"] == {"mode": "claude_code"}

@pytest.mark.asyncio
async def test_goal_preset_submission_carries_expanded_checkpoint_branching(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from moonmind.workflows.executions.preset_goal_scheduler import GoalPresetSchedule

    class FakePresetCatalogService:
        def __init__(self, session: Any) -> None:
            self.session = session

        async def expand_template(self, **kwargs: Any) -> dict[str, Any]:
            return {
                "steps": [{"id": "step-1", "title": "Run", "instructions": "Run"}],
                "appliedTemplate": {
                    "slug": kwargs["slug"],
                    "inputs": kwargs["inputs"],
                    "stepIds": ["step-1"],
                    "appliedAt": "2026-07-04T00:00:00+00:00",
                },
                "capabilities": [],
                "checkpointBranching": {
                    "enabled": True,
                    "triggers": ["failed_step"],
                    "maxBranchesPerCheckpoint": 2,
                    "maxTurnsPerBranch": 3,
                    "promotionPolicy": "approval_gated",
                    "defaultWorkspacePolicy": (
                        "apply_previous_execution_diff_to_clean_baseline"
                    ),
                    "runtimeContextPolicy": "fresh_agent_run",
                    "publishMode": "none",
                    "sideEffectPolicy": "isolated",
                    "branchTemplates": [
                        {
                            "label": "minimal_fix",
                            "instructionsRef": "art_template_minimal_fix",
                        }
                    ],
                },
            }

        async def sync_seed_templates(self, seed_dir: Path) -> None:
            raise AssertionError("seed sync should not be needed")

    monkeypatch.setattr(
        "api_service.api.routers.executions.schedule_preset_from_goal",
        lambda goal: GoalPresetSchedule(
            goal=goal,
            slug="checkpoint-enabled",
            inputs={},
            reason="test",
            issue_key=None,
        ),
    )
    monkeypatch.setattr(
        "api_service.services.presets.catalog.PresetCatalogService",
        FakePresetCatalogService,
    )

    task_payload = {"goal": "Run checkpoint-enabled preset"}
    await _expand_goal_preset_for_workflow_submission(
        task_payload=task_payload,
        request_payload={"repository": "MoonLadderStudios/MoonMind"},
        session=object(),
        user=SimpleNamespace(id=uuid4(), is_superuser=False),
    )

    assert task_payload["checkpointBranching"]["enabled"] is True
    assert task_payload["checkpointBranching"]["triggers"] == ["failed_step"]


def test_serialize_execution_includes_finish_summary_projection_fields():
    record = _build_execution_record(state=MoonMindWorkflowState.COMPLETED)
    record.close_status = TemporalExecutionCloseStatus.COMPLETED
    record.finish_outcome_code = "NO_CHANGES"
    record.finish_summary_json = {
        "schemaVersion": "v1",
        "finishOutcome": {
            "code": "NO_CHANGES",
            "stage": "publish",
            "reason": "publish skipped: no local changes",
        },
        "publish": {
            "status": "skipped",
            "reasonCode": "no_changes",
            "reason": "no local changes",
        },
    }

    payload = _serialize_execution(record).model_dump(by_alias=True, mode="json")

    assert payload["finishOutcomeCode"] == "NO_COMMIT"
    assert payload["finishSummary"]["finishOutcome"]["code"] == "NO_COMMIT"
    assert (
        payload["finishSummary"]["finishOutcome"]["reason"]
        == "No repository commit was needed."
    )
    assert payload["finishSummary"]["publish"]["reasonCode"] == "no_commit"
    assert (
        payload["finishSummary"]["publish"]["reason"]
        == "No repository changes were available to commit or publish."
    )

def test_serialize_execution_maps_no_commit_to_completed_dashboard_status():
    record = _build_execution_record(state=MoonMindWorkflowState.NO_COMMIT)
    record.close_status = TemporalExecutionCloseStatus.COMPLETED

    payload = _serialize_execution(record).model_dump(by_alias=True, mode="json")

    assert payload["state"] == "no_commit"
    assert payload["dashboardStatus"] == "completed"
    assert payload["status"] == "completed"
    assert payload["temporalStatus"] == "completed"
    assert payload["closeStatus"] == "completed"

def test_serialize_execution_includes_bounded_progress_without_step_details() -> None:
    record = _build_execution_record()
    record.memo = {
        **record.memo,
        "progress": {
            "total": 6,
            "pending": 2,
            "ready": 0,
            "executing": 1,
            "awaitingExternal": 0,
            "reviewing": 0,
            "completed": 3,
            "failed": 0,
            "skipped": 0,
            "canceled": 0,
            "currentStepTitle": "Run test suite",
            "updatedAt": "2026-04-04T18:11:15Z",
            "steps": [{"title": "too much detail"}],
            "logs": "must not leak",
            "artifacts": ["artifact-ref"],
            "stdout": "raw stdout",
            "stderr": "raw stderr",
            "diagnostics": {"providerPayload": "raw"},
        },
    }

    payload = _serialize_execution(record).model_dump(by_alias=True, mode="json")

    assert payload["progress"] == {
        "total": 6,
        "pending": 2,
        "ready": 0,
        "executing": 1,
        "awaitingExternal": 0,
        "reviewing": 0,
        "completed": 3,
        "failed": 0,
        "skipped": 0,
        "canceled": 0,
        "currentStepTitle": "Run test suite",
        "updatedAt": "2026-04-04T18:11:15Z",
    }

def test_serialize_execution_ignores_non_mapping_memo_for_progress() -> None:
    record = _build_execution_record()
    record.memo = None

    payload = _serialize_execution(record).model_dump(by_alias=True)

    assert payload["progress"] is None


def test_serialize_execution_nulls_progress_for_legacy_rows() -> None:
    payload = _serialize_execution(_build_execution_record()).model_dump(by_alias=True)

    assert payload["progress"] is None


def test_serialize_execution_normalizes_legacy_progress_keys() -> None:
    record = _build_execution_record()
    record.memo = {
        **record.memo,
        "progress": {
            "total": 3,
            "pending": 1,
            "ready": 0,
            "running": 1,
            "awaitingExternal": 0,
            "reviewing": 0,
            "succeeded": 1,
            "failed": 0,
            "skipped": 0,
            "canceled": 0,
            "currentStepTitle": "Run tests",
        },
    }

    payload = _serialize_execution(record).model_dump(by_alias=True)

    assert payload["progress"]["executing"] == 1
    assert payload["progress"]["completed"] == 1
    assert payload["progress"]["currentStepTitle"] == "Run tests"

def _override_temporal_client(app: FastAPI) -> AsyncMock:
    client = AsyncMock()
    app.dependency_overrides[get_temporal_client] = lambda: client
    return client

@pytest.fixture(autouse=True)
def _reset_default_runtime_for_legacy_tests(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Keep legacy hermetic unit tests on codex_cli while the product default is omnigent.

    The feat/omnigent branch changes the product default to ``omnigent``, which
    requires a real DB for plan compilation.  Legacy tests that do not set an
    explicit targetRuntime should remain on the previous hermetic default so
    they do not require DB mocking.
    """

    monkeypatch.setattr(settings.workflow, "default_runtime", "codex_cli")
    yield


_PERSISTED_SETTINGS_OVERRIDES = SettingsCatalogService._get_overrides


@pytest.fixture(autouse=True)
def settings_overrides(monkeypatch):
    """Keep router tests' settings storage hermetic, with explicit saved rows."""
    from api_service.services.settings_catalog import SettingsCatalogService

    overrides = {}

    async def get_overrides(_service, *, keys, **_kwargs):
        return {key: row for key, row in overrides.items() if key in set(keys)}

    monkeypatch.setattr(SettingsCatalogService, "_get_overrides", get_overrides)
    return overrides


@pytest.fixture
def client(monkeypatch) -> Iterator[tuple[TestClient, AsyncMock, SimpleNamespace]]:
    # This suite fakes the database that records the owner of a parent run.
    monkeypatch.setattr(
        "moonmind.security.acting_owner.workflow_owner_id",
        AsyncMock(return_value=OPERATOR_OWNER_ID),
    )
    app = FastAPI()
    app.include_router(router)
    service = AsyncMock()
    app.dependency_overrides[_get_service] = lambda: service
    app.dependency_overrides[get_async_session] = lambda: _artifact_session([])
    _override_temporal_client(app)
    user = _override_user_dependencies(app, is_superuser=False)

    with TestClient(app) as test_client:
        yield test_client, service, user

    app.dependency_overrides.clear()

def _client_with_service() -> Iterator[tuple[TestClient, AsyncMock]]:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    app.dependency_overrides[_get_service] = lambda: mock_service
    _override_temporal_client(app)
    _override_user_dependencies(app, is_superuser=True)

    with TestClient(app) as test_client:
        yield test_client, mock_service

    app.dependency_overrides.clear()

class _DashboardListSession:
    """Session double for the list path: no canonical rows, observable writes."""

    def __init__(self, rows: list[object] | None = None) -> None:
        self._rows = list(rows or [])
        self.commit = AsyncMock()
        self.rollback = AsyncMock()
        self.add = Mock()

    async def execute(self, _stmt: object) -> _ExecuteResult:
        return _ExecuteResult(self._rows)


def _visibility_row(
    workflow_id: str,
    *,
    status: Any,
    mm_state: str,
    start_time: datetime,
    close_time: datetime | None = None,
    memo: dict[str, Any] | None = None,
) -> SimpleNamespace:
    """A Temporal visibility row as ``Client.list_workflows`` yields it."""

    memo_value = {"title": f"Title {workflow_id}", **(memo or {})}

    async def _memo() -> dict[str, Any]:
        return dict(memo_value)

    return SimpleNamespace(
        id=workflow_id,
        run_id=f"run-{workflow_id}",
        namespace="default",
        workflow_type="MoonMind.UserWorkflow",
        status=status,
        start_time=start_time,
        close_time=close_time,
        execution_time=None,
        search_attributes={
            "mm_state": mm_state,
            "mm_owner_id": "system",
            "mm_owner_type": "system",
            "mm_entry": "run",
        },
        memo=_memo,
    )


def _dashboard_list_temporal_client(
    rows: list[object], *, next_page_token: bytes | None = None
) -> SimpleNamespace:
    """Temporal client double that serves one visibility page per list call."""

    class _WorkflowIterator:
        def __init__(self) -> None:
            self.current_page = list(rows)
            self.next_page_token = next_page_token

        async def fetch_next_page(self) -> None:
            return None

    handle = SimpleNamespace(
        describe=AsyncMock(),
        query=AsyncMock(side_effect=RuntimeError("no live progress query")),
    )
    return SimpleNamespace(
        operator_service=SimpleNamespace(
            list_search_attributes=AsyncMock(
                return_value=SimpleNamespace(custom_attributes={})
            )
        ),
        count_workflows=AsyncMock(return_value=SimpleNamespace(count=len(rows))),
        list_workflows=Mock(side_effect=lambda **_kwargs: _WorkflowIterator()),
        get_workflow_handle=Mock(return_value=handle),
        handle=handle,
    )


def _dashboard_list_app(
    temporal_client: SimpleNamespace,
    *,
    session: _DashboardListSession | None = None,
    is_superuser: bool = True,
) -> tuple[FastAPI, AsyncMock, _DashboardListSession]:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    list_session = session or _DashboardListSession()
    app.dependency_overrides[_get_service] = lambda: mock_service
    app.dependency_overrides[get_async_session] = lambda: list_session
    app.dependency_overrides[get_temporal_client] = lambda: temporal_client
    _override_user_dependencies(app, is_superuser=is_superuser)
    return app, mock_service, list_session


def test_list_executions_without_source_passes_filters_to_temporal_query() -> None:
    """MoonLadderStudios/MoonMind#5498: an omitted source reads Temporal
    visibility with the caller's filters and paging, not the projection DB."""
    temporal_client = _dashboard_list_temporal_client([])
    app, mock_service, _session = _dashboard_list_app(temporal_client)

    owner_id = uuid4()
    with TestClient(app) as test_client:
        response = test_client.get(
            "/api/executions",
            params={
                "workflowType": "MoonMind.UserWorkflow",
                "state": "executing",
                "entry": "run",
                "ownerType": "user",
                "ownerId": str(owner_id),
                "repo": "Moon/Mind",
                "integration": "github",
                "pageSize": 25,
                "nextPageToken": base64.b64encode(b"token-123").decode("ascii"),
            },
        )

    assert response.status_code == 200, response.text
    kwargs = temporal_client.list_workflows.call_args.kwargs
    query = kwargs["query"]
    assert 'WorkflowType="MoonMind.UserWorkflow"' in query
    assert 'mm_state="executing"' in query
    assert 'mm_owner_type="user"' in query
    assert f'mm_owner_id="{owner_id}"' in query
    assert 'mm_repo="Moon/Mind"' in query
    assert 'mm_integration="github"' in query
    assert kwargs["page_size"] == 25
    assert kwargs["next_page_token"] == b"token-123"
    mock_service.list_executions.assert_not_awaited()


def test_list_executions_omitted_source_matches_source_temporal() -> None:
    """MoonLadderStudios/MoonMind#5498: the same filter set returns the same
    result whether or not ``source=temporal`` is passed."""
    rows = [
        _visibility_row(
            "mm:parity-running",
            status=WorkflowExecutionStatus.RUNNING,
            mm_state="executing",
            start_time=datetime(2026, 4, 10, 9, 0, tzinfo=UTC),
        ),
        _visibility_row(
            "mm:parity-completed",
            status=WorkflowExecutionStatus.COMPLETED,
            mm_state="completed",
            start_time=datetime(2026, 4, 5, 9, 0, tzinfo=UTC),
            close_time=datetime(2026, 4, 5, 10, 0, tzinfo=UTC),
        ),
    ]
    temporal_client = _dashboard_list_temporal_client(
        rows, next_page_token=b"parity-next"
    )
    app, mock_service, session = _dashboard_list_app(temporal_client)
    filters = {
        "stateIn": "executing,completed",
        "createdFrom": "2026-04-01",
        "createdTo": "2026-04-30",
        "sort": "createdAt",
        "sortDir": "asc",
        "pageSize": 10,
    }

    bodies = []
    with TestClient(app) as test_client:
        for params in (filters, {**filters, "source": "temporal"}):
            response = test_client.get("/api/executions", params=params)
            assert response.status_code == 200, response.text
            body = response.json()
            body.pop("refreshedAt")
            bodies.append(body)

    omitted_call, temporal_call = temporal_client.list_workflows.call_args_list
    assert omitted_call.kwargs == temporal_call.kwargs
    query = omitted_call.kwargs["query"]
    assert (
        '((mm_state="executing" AND ExecutionStatus="Running") '
        'OR ExecutionStatus="Completed")'
    ) in query
    assert 'StartTime>="2026-04-01T00:00:00Z"' in query
    assert 'StartTime<="2026-04-30T23:59:59.999999Z"' in query
    assert "ORDER BY StartTime ASC" in query
    omitted_body, temporal_body = bodies
    assert omitted_body == temporal_body
    assert {item["workflowId"] for item in omitted_body["items"]} == {
        "mm:parity-running",
        "mm:parity-completed",
    }
    assert omitted_body["nextPageToken"] == base64.b64encode(b"parity-next").decode()
    mock_service.list_executions.assert_not_awaited()


@pytest.mark.parametrize("source_params", [{}, {"source": "temporal"}])
def test_list_executions_issues_no_per_row_describe_or_projection_write(
    source_params: dict[str, str],
) -> None:
    """MoonLadderStudios/MoonMind#5498: a list GET reads one visibility page;
    it never describes rows one at a time or rewrites their projections."""
    rows = [
        _visibility_row(
            f"mm:no-describe-{index}",
            status=(
                WorkflowExecutionStatus.RUNNING
                if index % 2
                else WorkflowExecutionStatus.COMPLETED
            ),
            mm_state="executing" if index % 2 else "completed",
            start_time=datetime(2026, 4, 4, 18, index, tzinfo=UTC),
            close_time=None if index % 2 else datetime(2026, 4, 4, 19, tzinfo=UTC),
        )
        for index in range(4)
    ]
    temporal_client = _dashboard_list_temporal_client(rows)
    app, mock_service, session = _dashboard_list_app(temporal_client)

    with TestClient(app) as test_client:
        response = test_client.get(
            "/api/executions", params={**source_params, "pageSize": 4}
        )

    assert response.status_code == 200, response.text
    assert len(response.json()["items"]) == 4
    temporal_client.list_workflows.assert_called_once()
    temporal_client.handle.describe.assert_not_awaited()
    # Only running UserWorkflows get a live progress query; no row is described.
    queried = {call.args[0] for call in temporal_client.get_workflow_handle.call_args_list}
    assert queried == {"mm:no-describe-1", "mm:no-describe-3"}
    for query_call in temporal_client.handle.query.await_args_list:
        assert query_call.args[0] == "get_progress"
    mock_service.list_executions.assert_not_awaited()
    session.commit.assert_not_awaited()
    session.add.assert_not_called()


def test_list_executions_rejects_unsupported_source() -> None:
    """An unsupported source is an error, not a silent fallback."""
    temporal_client = _dashboard_list_temporal_client([])
    app, mock_service, _session = _dashboard_list_app(temporal_client)

    with TestClient(app) as test_client:
        response = test_client.get("/api/executions", params={"source": "queue"})

    assert response.status_code == 422, response.text
    assert response.json()["detail"]["code"] == "invalid_execution_query"
    temporal_client.list_workflows.assert_not_called()
    mock_service.list_executions.assert_not_awaited()


@pytest.mark.parametrize("source_params", [{}, {"source": "temporal"}])
def test_list_executions_rejects_malformed_page_token(
    source_params: dict[str, str],
) -> None:
    """A malformed continuation token is a query error, not a server error."""
    temporal_client = _dashboard_list_temporal_client([])
    app, _mock_service, _session = _dashboard_list_app(temporal_client)

    with TestClient(app) as test_client:
        response = test_client.get(
            "/api/executions",
            params={**source_params, "nextPageToken": "bad"},
        )

    assert response.status_code == 422, response.text
    assert response.json()["detail"]["code"] == "invalid_execution_query"
    temporal_client.list_workflows.assert_not_called()


def test_create_task_shaped_execution_keeps_integration_as_metadata(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, user = client
    test_client.app.dependency_overrides[get_async_session] = lambda: _artifact_session([])
    service.create_execution.return_value = _build_execution_record()

    response = test_client.post(
        "/api/executions",
        json={
            "type": "task",
            "payload": {
                "repository": "MoonLadderStudios/MoonMind",
                "integration": "jira",
                "targetRuntime": "codex_cli",
                "task": {
                    "title": "Run Jira Implement for MM-770",
                    "instructions": "Complete Jira issue MM-770.",
                    "steps": [
                        {
                            "id": "step-1",
                            "title": "Implement",
                            "instructions": "Implement MM-770.",
                        }
                    ],
                },
            },
        },
    )

    assert response.status_code == 201
    kwargs = service.create_execution.await_args.kwargs
    assert kwargs["integration"] == "jira"
    assert "integration" not in kwargs["initial_parameters"]


@pytest.mark.parametrize("runtime", ["codex_cli", 'codex\\" OR WorkflowType="Injected'])
def test_list_executions_temporal_query_includes_target_runtime_filter(runtime) -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    app.dependency_overrides[_get_service] = lambda: mock_service
    _override_user_dependencies(app, is_superuser=True)

    class _WorkflowIterator:
        current_page: list[object] = []
        next_page_token: bytes | None = None

        async def fetch_next_page(self) -> None:
            return None

    temporal_client = SimpleNamespace(
        operator_service=SimpleNamespace(
            list_search_attributes=AsyncMock(
                return_value=SimpleNamespace(
                    custom_attributes={
                        "mm_target_runtime": SimpleNamespace(type=_TARGET_SEARCH_ATTRIBUTE_TYPE),
                    }
                )
            )
        ),
        count_workflows=AsyncMock(return_value=SimpleNamespace(count=0)),
        list_workflows=Mock(return_value=_WorkflowIterator()),
    )
    app.dependency_overrides[get_temporal_client] = lambda: temporal_client

    with TestClient(app) as test_client:
        response = test_client.get(
            "/api/executions",
            params={
                "source": "temporal",
                "targetRuntime": runtime,
            },
        )

    assert response.status_code == 200
    # MoonLadderStudios/MoonMind#3947: the direct-Temporal list shares the
    # registry product domain in its upstream query but always reports the
    # total as unknown (no count RPC — per-row exclusion filtering makes any
    # upstream total unprovable independent of which page was seen).
    query = temporal_client.list_workflows.call_args.kwargs["query"]
    assert 'WorkflowType="MoonMind.UserWorkflow"' in query
    assert 'mm_entry="user_workflow"' in query
    escaped_runtime = runtime.replace("\\", "\\\\").replace('"', '\\"')
    assert f'mm_target_runtime="{escaped_runtime}"' in query
    temporal_client.list_workflows.assert_called_once()
    temporal_client.count_workflows.assert_not_awaited()
    body = response.json()
    assert body["count"] is None
    assert body["countMode"] == "estimated_or_unknown"
    assert body["degradedCount"] is True

def test_list_executions_source_temporal_reports_unknown_count_without_count_rpc() -> None:
    """MoonLadderStudios/MoonMind#3947 (R1): a clean product page still reports
    an unknown total — an excluded type may sit entirely on a later page."""
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    app.dependency_overrides[_get_service] = lambda: mock_service

    class _EmptyCanonicalResult:
        def scalars(self) -> "_EmptyCanonicalResult":
            return self

        def all(self) -> list[TemporalExecutionCanonicalRecord]:
            return []

    class _Session:
        async def execute(self, _stmt: object) -> _EmptyCanonicalResult:
            return _EmptyCanonicalResult()

    app.dependency_overrides[get_async_session] = lambda: _Session()
    _override_user_dependencies(app, is_superuser=True)

    async def _memo():
        return {"title": "Count degraded"}

    workflow = SimpleNamespace(
        id="mm:wf-count-degraded",
        run_id="run-temporal",
        namespace="default",
        workflow_type="MoonMind.UserWorkflow",
        status="RUNNING",
        start_time=datetime(2026, 4, 4, 18, 0, tzinfo=UTC),
        close_time=None,
        execution_time=None,
        search_attributes={
            "mm_state": "executing",
            "mm_owner_id": "system",
            "mm_owner_type": "system",
            "mm_entry": "run",
        },
        memo=_memo,
    )

    class _WorkflowIterator:
        current_page = [workflow]
        next_page_token: bytes | None = None

        async def fetch_next_page(self) -> None:
            return None

    temporal_client = SimpleNamespace(
        operator_service=SimpleNamespace(
            list_search_attributes=AsyncMock(
                return_value=SimpleNamespace(custom_attributes={})
            )
        ),
        count_workflows=AsyncMock(return_value=SimpleNamespace(count=7)),
        list_workflows=Mock(return_value=_WorkflowIterator()),
    )
    app.dependency_overrides[get_temporal_client] = lambda: temporal_client

    with TestClient(app) as test_client:
        response = test_client.get(
            "/api/executions",
            params={"source": "temporal", "ownerType": "system"},
        )

    assert response.status_code == 200
    body = response.json()
    assert [item["workflowId"] for item in body["items"]] == ["mm:wf-count-degraded"]
    assert body["count"] is None
    assert body["countMode"] == "estimated_or_unknown"
    assert body["degradedCount"] is True
    temporal_client.list_workflows.assert_called_once()
    temporal_client.count_workflows.assert_not_awaited()

def test_list_executions_source_temporal_excluded_only_page_keeps_continuation() -> None:
    """MoonLadderStudios/MoonMind#3947 (R2): an excluded-only page returns zero
    items with the underlying continuation token preserved and an unknown
    total — navigable, not an empty repository or end of results."""
    import base64 as _base64

    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    app.dependency_overrides[_get_service] = lambda: mock_service

    class _EmptyCanonicalResult:
        def scalars(self) -> "_EmptyCanonicalResult":
            return self

        def all(self) -> list[TemporalExecutionCanonicalRecord]:
            return []

    class _Session:
        async def execute(self, _stmt: object) -> _EmptyCanonicalResult:
            return _EmptyCanonicalResult()

    app.dependency_overrides[get_async_session] = lambda: _Session()
    _override_user_dependencies(app, is_superuser=True)

    async def _memo():
        return {"title": "operator row"}

    operator_workflow = SimpleNamespace(
        id="mm:operator-1",
        run_id="run-operator",
        namespace="default",
        workflow_type="MoonMind.ProviderProfileManager",
        status="RUNNING",
        start_time=datetime(2026, 4, 4, 18, 0, tzinfo=UTC),
        close_time=None,
        execution_time=None,
        search_attributes={},
        memo=_memo,
    )

    class _WorkflowIterator:
        current_page = [operator_workflow]
        next_page_token: bytes | None = b"underlying-token"

        async def fetch_next_page(self) -> None:
            return None

    temporal_client = SimpleNamespace(
        operator_service=SimpleNamespace(
            list_search_attributes=AsyncMock(
                return_value=SimpleNamespace(custom_attributes={})
            )
        ),
        count_workflows=AsyncMock(return_value=SimpleNamespace(count=9)),
        list_workflows=Mock(return_value=_WorkflowIterator()),
    )
    app.dependency_overrides[get_temporal_client] = lambda: temporal_client

    with TestClient(app) as test_client:
        response = test_client.get(
            "/api/executions",
            params={"source": "temporal", "ownerType": "system"},
        )

    assert response.status_code == 200
    body = response.json()
    assert body["items"] == []
    assert body["nextPageToken"] == _base64.b64encode(b"underlying-token").decode("utf-8")
    assert body["count"] is None
    assert body["countMode"] == "estimated_or_unknown"
    assert body["degradedCount"] is True
    temporal_client.count_workflows.assert_not_awaited()

def test_list_executions_source_temporal_mixed_page_filters_and_stays_bounded() -> None:
    """MoonLadderStudios/MoonMind#3947 (R1/R2): a mixed upstream page filters
    per row through the registry policy, keeps the underlying continuation
    token, and still reports an unknown total — with a single bounded fetch
    (no overscan drain, no count RPC)."""
    import base64 as _base64

    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    app.dependency_overrides[_get_service] = lambda: mock_service

    class _EmptyCanonicalResult:
        def scalars(self) -> "_EmptyCanonicalResult":
            return self

        def all(self) -> list[TemporalExecutionCanonicalRecord]:
            return []

    class _Session:
        async def execute(self, _stmt: object) -> _EmptyCanonicalResult:
            return _EmptyCanonicalResult()

    app.dependency_overrides[get_async_session] = lambda: _Session()
    _override_user_dependencies(app, is_superuser=True)

    async def _product_memo():
        return {"title": "Product row"}

    async def _operator_memo():
        return {"title": "operator row"}

    product_workflow = SimpleNamespace(
        id="mm:wf-product-1",
        run_id="run-product",
        namespace="default",
        workflow_type="MoonMind.UserWorkflow",
        status="RUNNING",
        start_time=datetime(2026, 4, 4, 18, 0, tzinfo=UTC),
        close_time=None,
        execution_time=None,
        search_attributes={
            "mm_state": "executing",
            "mm_owner_id": "system",
            "mm_owner_type": "system",
            "mm_entry": "run",
        },
        memo=_product_memo,
    )
    operator_workflow = SimpleNamespace(
        id="mm:operator-1",
        run_id="run-operator",
        namespace="default",
        workflow_type="MoonMind.ProviderProfileManager",
        status="RUNNING",
        start_time=datetime(2026, 4, 4, 18, 0, tzinfo=UTC),
        close_time=None,
        execution_time=None,
        search_attributes={},
        memo=_operator_memo,
    )

    fetch_calls = 0

    class _WorkflowIterator:
        current_page = [product_workflow, operator_workflow]
        next_page_token: bytes | None = b"underlying-token"

        async def fetch_next_page(self) -> None:
            nonlocal fetch_calls
            fetch_calls += 1
            return None

    temporal_client = SimpleNamespace(
        operator_service=SimpleNamespace(
            list_search_attributes=AsyncMock(
                return_value=SimpleNamespace(custom_attributes={})
            )
        ),
        count_workflows=AsyncMock(return_value=SimpleNamespace(count=9)),
        list_workflows=Mock(return_value=_WorkflowIterator()),
    )
    app.dependency_overrides[get_temporal_client] = lambda: temporal_client

    with TestClient(app) as test_client:
        response = test_client.get(
            "/api/executions",
            params={"source": "temporal", "ownerType": "system"},
        )

    assert response.status_code == 200
    body = response.json()
    # Only the product row survives per-row registry filtering; the operator
    # row is dropped without leaking its type.
    assert [item["workflowId"] for item in body["items"]] == ["mm:wf-product-1"]
    assert "ProviderProfileManager" not in response.text
    # Later pages may still hold excluded types, so the total stays unknown.
    assert body["count"] is None
    assert body["countMode"] == "estimated_or_unknown"
    assert body["degradedCount"] is True
    # Bounded continuation: the underlying token is preserved for Next, with
    # exactly one upstream fetch and no count RPC.
    assert body["nextPageToken"] == _base64.b64encode(b"underlying-token").decode("utf-8")
    assert fetch_calls == 1
    temporal_client.list_workflows.assert_called_once()
    temporal_client.count_workflows.assert_not_awaited()

def test_product_temporal_scope_query_derives_from_registry(monkeypatch) -> None:
    """MoonLadderStudios/MoonMind#3947 (R1): the upstream product-domain clause
    tracks the registry instead of a hardcoded type string."""
    from moonmind.workflows.temporal import workflow_registry

    query = executions_module._product_temporal_scope_query()
    for product_type in workflow_registry.product_workflow_types():
        assert f'WorkflowType="{product_type}"' in query
    assert 'mm_entry="user_workflow"' in query

    monkeypatch.setattr(
        executions_module,
        "product_workflow_types",
        lambda: ("MoonMind.UserWorkflow", "MoonMind.FutureProduct"),
    )
    multi_query = executions_module._product_temporal_scope_query()
    assert 'WorkflowType="MoonMind.UserWorkflow"' in multi_query
    assert 'WorkflowType="MoonMind.FutureProduct"' in multi_query
    # Entry values for future product types are not guessed.
    assert 'mm_entry=' not in multi_query

@pytest.mark.asyncio
async def test_get_owned_execution_hides_projection_type_from_non_admin() -> None:
    """MoonLadderStudios/MoonMind#3947 (R4): authorization before disclosure —
    non-admins get generic not-found without the internal type; admins keep
    the reason code for diagnostics."""
    from fastapi import HTTPException as _HTTPException

    from moonmind.workflows.temporal.workflow_registry import (
        WorkflowProjectionExcluded as _Excluded,
    )

    service = AsyncMock()
    service.describe_execution.side_effect = _Excluded(
        "MoonMind.ProviderProfileManager"
    )
    ordinary_user = SimpleNamespace(id="user-1", is_superuser=False)
    with pytest.raises(_HTTPException) as exc_info:
        await executions_module._get_owned_execution(
            service=service, workflow_id="mm:operator-1", user=ordinary_user
        )
    assert exc_info.value.status_code == 404
    assert exc_info.value.detail["code"] == "execution_not_found"
    assert "ProviderProfileManager" not in str(exc_info.value.detail)

    from moonmind.security.operator_admission import OperatorAdmission

    admin_user = OperatorAdmission(via="loopback")
    with pytest.raises(_HTTPException) as admin_exc_info:
        await executions_module._get_owned_execution(
            service=service, workflow_id="mm:operator-1", user=admin_user
        )
    assert admin_exc_info.value.status_code == 404
    assert admin_exc_info.value.detail["code"] == "workflow_type_operator_only"

def test_list_executions_temporal_query_includes_canonical_state_filters() -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    app.dependency_overrides[_get_service] = lambda: mock_service
    _override_user_dependencies(app, is_superuser=True)

    class _WorkflowIterator:
        current_page: list[object] = []
        next_page_token: bytes | None = None

        async def fetch_next_page(self) -> None:
            return None

    temporal_client = SimpleNamespace(
        operator_service=SimpleNamespace(
            list_search_attributes=AsyncMock(
                return_value=SimpleNamespace(
                    custom_attributes={
                        "mm_target_runtime": SimpleNamespace(type=_TARGET_SEARCH_ATTRIBUTE_TYPE),
                        "mm_target_skill": SimpleNamespace(type=_TARGET_SEARCH_ATTRIBUTE_TYPE),
                    }
                )
            )
        ),
        count_workflows=AsyncMock(return_value=SimpleNamespace(count=0)),
        list_workflows=Mock(return_value=_WorkflowIterator()),
    )
    app.dependency_overrides[get_temporal_client] = lambda: temporal_client

    with TestClient(app) as test_client:
        response = test_client.get(
            "/api/executions",
            params={
                "source": "temporal",
                "stateIn": "completed,failed",
            },
        )

    assert response.status_code == 200
    query = temporal_client.list_workflows.call_args.kwargs["query"]
    assert 'WorkflowType="MoonMind.UserWorkflow"' in query
    assert 'mm_entry="user_workflow"' in query
    # ``completed`` and ``failed`` are terminal states; the executions list
    # filter resolves them to the Temporal ``ExecutionStatus`` so closed
    # workflows whose ``mm_state`` search attribute was never updated still
    # match the user's selection.
    assert 'ExecutionStatus="Completed"' in query
    assert 'ExecutionStatus="Failed"' in query
    assert 'ExecutionStatus="Terminated"' in query
    assert 'ExecutionStatus="TimedOut"' in query
    assert 'mm_state="completed"' not in query
    assert 'mm_state="failed"' not in query


def test_list_executions_temporal_query_anchors_non_terminal_state_to_running_status() -> None:
    """Selecting ``AWAITING DEP`` must not match closed workflows whose
    ``mm_state`` search attribute was left at ``waiting_on_dependencies``
    when they were canceled or failed.
    """

    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    app.dependency_overrides[_get_service] = lambda: mock_service
    _override_user_dependencies(app, is_superuser=True)

    class _WorkflowIterator:
        current_page: list[object] = []
        next_page_token: bytes | None = None

        async def fetch_next_page(self) -> None:
            return None

    temporal_client = SimpleNamespace(
        operator_service=SimpleNamespace(
            list_search_attributes=AsyncMock(
                return_value=SimpleNamespace(
                    custom_attributes={
                        "mm_target_runtime": SimpleNamespace(type=_TARGET_SEARCH_ATTRIBUTE_TYPE),
                    }
                )
            )
        ),
        count_workflows=AsyncMock(return_value=SimpleNamespace(count=0)),
        list_workflows=Mock(return_value=_WorkflowIterator()),
    )
    app.dependency_overrides[get_temporal_client] = lambda: temporal_client

    with TestClient(app) as test_client:
        response = test_client.get(
            "/api/executions",
            params={
                "source": "temporal",
                "stateIn": "waiting_on_dependencies",
            },
        )

    assert response.status_code == 200
    query = temporal_client.list_workflows.call_args.kwargs["query"]
    assert 'mm_state="waiting_on_dependencies"' in query
    assert 'ExecutionStatus="Running"' in query
    assert 'ExecutionStatus="Failed"' not in query
    assert 'ExecutionStatus="Canceled"' not in query


def test_list_executions_temporal_query_mixes_terminal_and_non_terminal_state_filters() -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    app.dependency_overrides[_get_service] = lambda: mock_service
    _override_user_dependencies(app, is_superuser=True)

    class _WorkflowIterator:
        current_page: list[object] = []
        next_page_token: bytes | None = None

        async def fetch_next_page(self) -> None:
            return None

    temporal_client = SimpleNamespace(
        operator_service=SimpleNamespace(
            list_search_attributes=AsyncMock(
                return_value=SimpleNamespace(
                    custom_attributes={
                        "mm_target_runtime": SimpleNamespace(type=_TARGET_SEARCH_ATTRIBUTE_TYPE),
                    }
                )
            )
        ),
        count_workflows=AsyncMock(return_value=SimpleNamespace(count=0)),
        list_workflows=Mock(return_value=_WorkflowIterator()),
    )
    app.dependency_overrides[get_temporal_client] = lambda: temporal_client

    with TestClient(app) as test_client:
        response = test_client.get(
            "/api/executions",
            params={
                "source": "temporal",
                "stateIn": "waiting_on_dependencies,canceled",
            },
        )

    assert response.status_code == 200
    query = temporal_client.list_workflows.call_args.kwargs["query"]
    assert 'mm_state="waiting_on_dependencies"' in query
    assert 'ExecutionStatus="Running"' in query
    assert 'ExecutionStatus="Canceled"' in query


def test_list_executions_temporal_query_supports_repeated_canonical_filters() -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    app.dependency_overrides[_get_service] = lambda: mock_service
    _override_user_dependencies(app, is_superuser=True)

    class _WorkflowIterator:
        current_page: list[object] = []
        next_page_token: bytes | None = None

        async def fetch_next_page(self) -> None:
            return None

    temporal_client = SimpleNamespace(
        operator_service=SimpleNamespace(
            list_search_attributes=AsyncMock(
                return_value=SimpleNamespace(
                    custom_attributes={
                        "mm_target_runtime": SimpleNamespace(type=_TARGET_SEARCH_ATTRIBUTE_TYPE),
                        "mm_target_skill": SimpleNamespace(type=_TARGET_SEARCH_ATTRIBUTE_TYPE),
                    }
                )
            )
        ),
        count_workflows=AsyncMock(return_value=SimpleNamespace(count=0)),
        list_workflows=Mock(return_value=_WorkflowIterator()),
    )
    app.dependency_overrides[get_temporal_client] = lambda: temporal_client

    with TestClient(app) as test_client:
        response = test_client.get(
            "/api/executions",
            params=[
                ("source", "temporal"),
                ("targetRuntimeIn", "codex_cli"),
                ("targetRuntimeIn", "claude_code"),
                ("targetRuntimeIn", ""),
                ("repoIn", "Moon/Mind,moon/sidecar"),
                ("repoIn", "Moon/Mind"),
            ],
        )

    assert response.status_code == 200
    query = temporal_client.list_workflows.call_args.kwargs["query"]
    assert '(mm_target_runtime="codex_cli" OR mm_target_runtime="claude_code")' in query
    assert '(mm_repo="Moon/Mind" OR mm_repo="moon/sidecar")' in query


def test_list_executions_temporal_query_includes_legacy_no_commit_visibility_alias() -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    app.dependency_overrides[_get_service] = lambda: mock_service
    _override_user_dependencies(app, is_superuser=True)

    class _WorkflowIterator:
        current_page: list[object] = []
        next_page_token: bytes | None = None

        async def fetch_next_page(self) -> None:
            return None

    temporal_client = SimpleNamespace(
        operator_service=SimpleNamespace(
            list_search_attributes=AsyncMock(
                return_value=SimpleNamespace(custom_attributes={})
            )
        ),
        count_workflows=AsyncMock(return_value=SimpleNamespace(count=0)),
        list_workflows=Mock(return_value=_WorkflowIterator()),
    )
    app.dependency_overrides[get_temporal_client] = lambda: temporal_client

    with TestClient(app) as test_client:
        response = test_client.get(
            "/api/executions",
            params={"source": "temporal", "state": "no_commit"},
        )

    assert response.status_code == 200
    query = temporal_client.list_workflows.call_args.kwargs["query"]
    assert '(mm_state="no_commit" OR mm_state="no_changes")' in query


def test_list_executions_temporal_query_excludes_legacy_no_commit_visibility_alias() -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    app.dependency_overrides[_get_service] = lambda: mock_service
    _override_user_dependencies(app, is_superuser=True)

    class _WorkflowIterator:
        current_page: list[object] = []
        next_page_token: bytes | None = None

        async def fetch_next_page(self) -> None:
            return None

    temporal_client = SimpleNamespace(
        operator_service=SimpleNamespace(
            list_search_attributes=AsyncMock(
                return_value=SimpleNamespace(custom_attributes={})
            )
        ),
        count_workflows=AsyncMock(return_value=SimpleNamespace(count=0)),
        list_workflows=Mock(return_value=_WorkflowIterator()),
    )
    app.dependency_overrides[get_temporal_client] = lambda: temporal_client

    with TestClient(app) as test_client:
        response = test_client.get(
            "/api/executions",
            params={"source": "temporal", "stateNotIn": "no_commit"},
        )

    assert response.status_code == 200
    query = temporal_client.list_workflows.call_args.kwargs["query"]
    assert 'mm_state!="no_commit"' in query
    assert 'mm_state!="no_changes"' in query


def test_list_executions_temporal_query_ignores_empty_canonical_state_for_legacy_state() -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    app.dependency_overrides[_get_service] = lambda: mock_service
    _override_user_dependencies(app, is_superuser=True)

    class _WorkflowIterator:
        current_page: list[object] = []
        next_page_token: bytes | None = None

        async def fetch_next_page(self) -> None:
            return None

    temporal_client = SimpleNamespace(
        operator_service=SimpleNamespace(
            list_search_attributes=AsyncMock(
                return_value=SimpleNamespace(
                    custom_attributes={
                        "mm_target_runtime": SimpleNamespace(type=_TARGET_SEARCH_ATTRIBUTE_TYPE),
                        "mm_target_skill": SimpleNamespace(type=_TARGET_SEARCH_ATTRIBUTE_TYPE),
                    }
                )
            )
        ),
        count_workflows=AsyncMock(return_value=SimpleNamespace(count=0)),
        list_workflows=Mock(return_value=_WorkflowIterator()),
    )
    app.dependency_overrides[get_temporal_client] = lambda: temporal_client

    with TestClient(app) as test_client:
        response = test_client.get(
            "/api/executions",
            params=[
                ("source", "temporal"),
                ("state", "completed"),
                ("stateIn", ""),
            ],
        )

    assert response.status_code == 200
    query = temporal_client.list_workflows.call_args.kwargs["query"]
    assert 'ExecutionStatus="Completed"' in query
    assert 'mm_state="completed"' not in query

def test_list_executions_temporal_query_rejects_contradictory_canonical_filters() -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    app.dependency_overrides[_get_service] = lambda: mock_service
    _override_user_dependencies(app, is_superuser=True)

    temporal_client = SimpleNamespace(
        count_workflows=AsyncMock(),
        list_workflows=Mock(),
    )
    app.dependency_overrides[get_temporal_client] = lambda: temporal_client

    with TestClient(app) as test_client:
        response = test_client.get(
            "/api/executions",
            params={
                "source": "temporal",
                "stateIn": "completed",
                "stateNotIn": "canceled",
            },
        )

    assert response.status_code == 422
    assert response.json()["detail"] == {
        "code": "invalid_execution_query",
        "message": "Cannot combine stateIn and stateNotIn.",
    }
    temporal_client.count_workflows.assert_not_called()

def test_list_executions_temporal_query_includes_canonical_runtime_skill_and_repo_filters() -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    app.dependency_overrides[_get_service] = lambda: mock_service
    _override_user_dependencies(app, is_superuser=True)

    class _WorkflowIterator:
        current_page: list[object] = []
        next_page_token: bytes | None = None

        async def fetch_next_page(self) -> None:
            return None

    temporal_client = SimpleNamespace(
        operator_service=SimpleNamespace(
            list_search_attributes=AsyncMock(
                return_value=SimpleNamespace(
                    custom_attributes={
                        "mm_target_runtime": SimpleNamespace(type=_TARGET_SEARCH_ATTRIBUTE_TYPE),
                        "mm_target_skill": SimpleNamespace(type=_TARGET_SEARCH_ATTRIBUTE_TYPE),
                    }
                )
            )
        ),
        count_workflows=AsyncMock(return_value=SimpleNamespace(count=0)),
        list_workflows=Mock(return_value=_WorkflowIterator()),
    )
    app.dependency_overrides[get_temporal_client] = lambda: temporal_client

    with TestClient(app) as test_client:
        response = test_client.get(
            "/api/executions",
            params={
                "source": "temporal",
                "targetRuntimeIn": "codex_cli,claude_code",
                "targetSkillIn": "moonspec-implement",
                "repoIn": "Moon/Mind",
                "repoExact": "owner/repo",
            },
        )

    assert response.status_code == 200
    query = temporal_client.list_workflows.call_args.kwargs["query"]
    assert '(mm_target_runtime="codex_cli" OR mm_target_runtime="claude_code")' in query
    assert 'mm_target_skill="moonspec-implement"' in query
    assert 'mm_repo="owner/repo"' in query
    assert 'mm_repo="Moon/Mind"' not in query

def test_list_executions_temporal_runtime_skill_filters_degrade_when_unregistered() -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    app.dependency_overrides[_get_service] = lambda: mock_service
    _override_user_dependencies(app, is_superuser=True)

    temporal_client = SimpleNamespace(
        operator_service=SimpleNamespace(
            list_search_attributes=AsyncMock(
                return_value=SimpleNamespace(custom_attributes={})
            )
        ),
        count_workflows=AsyncMock(return_value=SimpleNamespace(count=0)),
        list_workflows=Mock(),
    )
    app.dependency_overrides[get_temporal_client] = lambda: temporal_client

    with TestClient(app) as test_client:
        response = test_client.get(
            "/api/executions",
            params={
                "source": "temporal",
                "targetRuntime": "codex_cli",
                "targetSkillIn": "moonspec-implement",
            },
        )

    assert response.status_code == 200
    body = response.json()
    assert body["items"] == []
    assert body["count"] is None
    assert body["countMode"] == "estimated_or_unknown"
    assert body["degradedCount"] is True
    temporal_client.count_workflows.assert_not_called()
    temporal_client.list_workflows.assert_not_called()

@pytest.mark.asyncio
async def test_optional_temporal_search_attribute_detection_rejects_wrong_type() -> None:
    _optional_temporal_search_attributes_cache.clear()
    temporal_client = SimpleNamespace(
        namespace="default",
        operator_service=SimpleNamespace(
            list_search_attributes=AsyncMock(
                return_value=SimpleNamespace(
                    custom_attributes={
                        "mm_target_runtime": SimpleNamespace(type=1),
                        "mm_target_skill": SimpleNamespace(type=_TARGET_SEARCH_ATTRIBUTE_TYPE),
                    }
                )
            )
        ),
    )

    usable = await _detect_optional_temporal_search_attributes(temporal_client)

    assert "mm_target_runtime" not in usable
    assert "mm_target_skill" in usable


@pytest.mark.asyncio
async def test_optional_temporal_search_attribute_detection_uses_fresh_cache() -> None:
    _optional_temporal_search_attributes_cache.clear()
    operator_service = SimpleNamespace(
        list_search_attributes=AsyncMock(
            return_value=SimpleNamespace(
                custom_attributes={
                    "mm_target_runtime": SimpleNamespace(type=_TARGET_SEARCH_ATTRIBUTE_TYPE),
                    "mm_target_skill": SimpleNamespace(type=_TARGET_SEARCH_ATTRIBUTE_TYPE),
                }
            )
        )
    )
    temporal_client = SimpleNamespace(
        namespace="default",
        operator_service=operator_service,
    )

    first = await _detect_optional_temporal_search_attributes(temporal_client)
    second = await _detect_optional_temporal_search_attributes(temporal_client)

    assert first == frozenset({"mm_target_runtime", "mm_target_skill"})
    assert second == first
    operator_service.list_search_attributes.assert_awaited_once()


@pytest.mark.asyncio
async def test_optional_temporal_search_attribute_detection_falls_back_to_stale_cache() -> None:
    _optional_temporal_search_attributes_cache.clear()
    operator_service = SimpleNamespace(
        list_search_attributes=AsyncMock(side_effect=RuntimeError("temporal unavailable"))
    )
    temporal_client = SimpleNamespace(
        namespace="default",
        operator_service=operator_service,
    )
    cache_key = ("default", id(operator_service))
    loop_time = asyncio.get_running_loop().time()
    cached = frozenset({"mm_target_runtime"})
    _optional_temporal_search_attributes_cache[cache_key] = (
        loop_time - _OPTIONAL_TEMPORAL_SEARCH_ATTRIBUTES_CACHE_TTL_SECONDS - 1.0,
        cached,
    )

    usable = await _detect_optional_temporal_search_attributes(temporal_client)

    assert usable == cached
    operator_service.list_search_attributes.assert_awaited_once()

def test_list_executions_temporal_query_prefers_canonical_filters_over_legacy_exact_params() -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    app.dependency_overrides[_get_service] = lambda: mock_service
    _override_user_dependencies(app, is_superuser=True)

    class _WorkflowIterator:
        current_page: list[object] = []
        next_page_token: bytes | None = None

        async def fetch_next_page(self) -> None:
            return None

    temporal_client = SimpleNamespace(
        operator_service=SimpleNamespace(
            list_search_attributes=AsyncMock(
                return_value=SimpleNamespace(
                    custom_attributes={
                        "mm_target_runtime": SimpleNamespace(type=_TARGET_SEARCH_ATTRIBUTE_TYPE),
                        "mm_target_skill": SimpleNamespace(type=_TARGET_SEARCH_ATTRIBUTE_TYPE),
                    }
                )
            )
        ),
        count_workflows=AsyncMock(return_value=SimpleNamespace(count=0)),
        list_workflows=Mock(return_value=_WorkflowIterator()),
    )
    app.dependency_overrides[get_temporal_client] = lambda: temporal_client

    with TestClient(app) as test_client:
        response = test_client.get(
            "/api/executions",
            params={
                "source": "temporal",
                "state": "executing",
                "stateIn": "completed",
                "repo": "legacy/repo",
                "repoExact": "owner/repo",
                "targetRuntime": "codex_cli",
                "targetRuntimeIn": "claude_code",
            },
        )

    assert response.status_code == 200
    query = temporal_client.list_workflows.call_args.kwargs["query"]
    assert (
        '(ExecutionStatus="Completed")' in query
        or 'ExecutionStatus="Completed"' in query
    )
    assert 'mm_state="executing"' not in query
    assert 'mm_repo="owner/repo"' in query
    assert 'mm_repo="legacy/repo"' not in query
    assert 'mm_target_runtime="codex_cli"' in query
    assert 'mm_target_runtime="claude_code"' not in query

def test_list_executions_temporal_query_includes_canonical_date_bounds() -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    app.dependency_overrides[_get_service] = lambda: mock_service
    _override_user_dependencies(app, is_superuser=True)

    class _WorkflowIterator:
        current_page: list[object] = []
        next_page_token: bytes | None = None

        async def fetch_next_page(self) -> None:
            return None

    temporal_client = SimpleNamespace(
        operator_service=SimpleNamespace(
            list_search_attributes=AsyncMock(
                return_value=SimpleNamespace(
                    custom_attributes={
                        "mm_title": SimpleNamespace(type=_TARGET_SEARCH_ATTRIBUTE_TYPE),
                    }
                )
            )
        ),
        count_workflows=AsyncMock(return_value=SimpleNamespace(count=0)),
        list_workflows=Mock(return_value=_WorkflowIterator()),
    )
    app.dependency_overrides[get_temporal_client] = lambda: temporal_client

    with TestClient(app) as test_client:
        response = test_client.get(
            "/api/executions",
            params={
                "source": "temporal",
                "scheduledFrom": "2026-05-01",
                "scheduledTo": "2026-05-05",
                "updatedFrom": "2026-05-04",
                "updatedTo": "2026-05-08",
                "createdFrom": "2026-05-02",
                "createdTo": "2026-05-06",
                "finishedFrom": "2026-05-03",
                "finishedTo": "2026-05-07",
                "scheduledBlank": "exclude",
                "finishedBlank": "exclude",
            },
        )

    assert response.status_code == 200
    query = temporal_client.list_workflows.call_args.kwargs["query"]
    assert "mm_scheduled_for IS NOT NULL" in query
    assert 'mm_scheduled_for>="2026-05-01T00:00:00Z"' in query
    assert 'mm_scheduled_for<="2026-05-05T23:59:59.999999Z"' in query
    assert (
        '(CloseTime IS NOT NULL AND CloseTime>="2026-05-04T00:00:00Z" '
        'AND CloseTime<="2026-05-08T23:59:59.999999Z")'
    ) in query
    assert (
        '(CloseTime IS NULL AND mm_scheduled_for IS NOT NULL '
        'AND mm_scheduled_for>="2026-05-04T00:00:00Z" '
        'AND mm_scheduled_for<="2026-05-08T23:59:59.999999Z")'
    ) in query
    assert (
        '(CloseTime IS NULL AND mm_scheduled_for IS NULL '
        'AND StartTime>="2026-05-04T00:00:00Z" '
        'AND StartTime<="2026-05-08T23:59:59.999999Z")'
    ) in query
    assert 'StartTime>="2026-05-02T00:00:00Z"' in query
    assert 'StartTime<="2026-05-06T23:59:59.999999Z"' in query
    assert "CloseTime IS NOT NULL" in query
    assert 'CloseTime>="2026-05-03T00:00:00Z"' in query
    assert 'CloseTime<="2026-05-07T23:59:59.999999Z"' in query

def test_list_executions_temporal_query_includes_blank_date_filter_semantics() -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    app.dependency_overrides[_get_service] = lambda: mock_service
    _override_user_dependencies(app, is_superuser=True)

    class _WorkflowIterator:
        current_page: list[object] = []
        next_page_token: bytes | None = None

        async def fetch_next_page(self) -> None:
            return None

    temporal_client = SimpleNamespace(
        operator_service=SimpleNamespace(
            list_search_attributes=AsyncMock(
                return_value=SimpleNamespace(
                    custom_attributes={
                        "mm_title": SimpleNamespace(type=_TARGET_SEARCH_ATTRIBUTE_TYPE),
                    }
                )
            )
        ),
        count_workflows=AsyncMock(return_value=SimpleNamespace(count=0)),
        list_workflows=Mock(return_value=_WorkflowIterator()),
    )
    app.dependency_overrides[get_temporal_client] = lambda: temporal_client

    with TestClient(app) as test_client:
        response = test_client.get(
            "/api/executions",
            params={
                "source": "temporal",
                "scheduledFrom": "2026-05-01",
                "scheduledBlank": "include",
                "finishedBlank": "include",
            },
        )

    assert response.status_code == 200
    query = temporal_client.list_workflows.call_args.kwargs["query"]
    assert '(mm_scheduled_for IS NULL OR (mm_scheduled_for>="2026-05-01T00:00:00Z"))' in query
    assert "CloseTime IS NULL" in query

def test_list_executions_temporal_query_supports_sort_and_text_filters() -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    app.dependency_overrides[_get_service] = lambda: mock_service
    _override_user_dependencies(app, is_superuser=True)

    class _WorkflowIterator:
        current_page: list[object] = []
        next_page_token: bytes | None = None

        async def fetch_next_page(self) -> None:
            return None

    temporal_client = SimpleNamespace(
        operator_service=SimpleNamespace(
            list_search_attributes=AsyncMock(
                return_value=SimpleNamespace(
                    custom_attributes={
                        "mm_title": SimpleNamespace(type=_TARGET_SEARCH_ATTRIBUTE_TYPE),
                    }
                )
            )
        ),
        count_workflows=AsyncMock(return_value=SimpleNamespace(count=0)),
        list_workflows=Mock(return_value=_WorkflowIterator()),
    )
    app.dependency_overrides[get_temporal_client] = lambda: temporal_client

    with TestClient(app) as test_client:
        response = test_client.get(
            "/api/executions",
            params={
                "source": "temporal",
                "repoContains": "Moon",
                "workflowIdContains": "wf-",
                "titleContains": "release",
                "sort": "createdAt",
                "sortDir": "asc",
            },
        )

    assert response.status_code == 200
    # MoonLadderStudios/MoonMind#3947: no count RPC on the direct-Temporal list
    # path — filter assertions target the list query (the shared builder still
    # keeps ORDER BY out of the count shape and on the ordered list shape).
    list_query = temporal_client.list_workflows.call_args.kwargs["query"]
    assert 'mm_repo STARTS_WITH "Moon"' in list_query
    assert 'WorkflowId STARTS_WITH "wf-"' in list_query
    assert 'mm_title = "release"' in list_query
    assert list_query.endswith("ORDER BY StartTime ASC")


def test_list_executions_temporal_query_omits_order_by_for_keyword_list_target_sort() -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    app.dependency_overrides[_get_service] = lambda: mock_service
    _override_user_dependencies(app, is_superuser=True)

    class _WorkflowIterator:
        current_page: list[object] = []
        next_page_token: bytes | None = None

        async def fetch_next_page(self) -> None:
            return None

    temporal_client = SimpleNamespace(
        operator_service=SimpleNamespace(
            list_search_attributes=AsyncMock(
                return_value=SimpleNamespace(
                    custom_attributes={
                        "mm_target_runtime": SimpleNamespace(
                            type=_TARGET_SEARCH_ATTRIBUTE_TYPE
                        ),
                    }
                )
            )
        ),
        count_workflows=AsyncMock(return_value=SimpleNamespace(count=0)),
        list_workflows=Mock(return_value=_WorkflowIterator()),
    )
    app.dependency_overrides[get_temporal_client] = lambda: temporal_client

    with TestClient(app) as test_client:
        response = test_client.get(
            "/api/executions",
            params={
                "source": "temporal",
                "targetRuntime": "codex_cli",
                "sort": "targetRuntime",
                "sortDir": "asc",
            },
        )

    assert response.status_code == 200
    list_query = temporal_client.list_workflows.call_args.kwargs["query"]
    assert 'mm_target_runtime="codex_cli"' in list_query
    assert "ORDER BY" not in list_query


def _title_filter_client(page: list[object] | None = None) -> SimpleNamespace:
    class _WorkflowIterator:
        current_page: list[object] = list(page or [])
        next_page_token: bytes | None = None

        async def fetch_next_page(self) -> None:
            return None

    return SimpleNamespace(
        operator_service=SimpleNamespace(
            list_search_attributes=AsyncMock(
                return_value=SimpleNamespace(
                    custom_attributes={
                        "mm_title": SimpleNamespace(type=_TARGET_SEARCH_ATTRIBUTE_TYPE),
                    }
                )
            )
        ),
        count_workflows=AsyncMock(return_value=SimpleNamespace(count=0)),
        list_workflows=Mock(return_value=_WorkflowIterator()),
    )


def _title_filter_app(temporal_client: SimpleNamespace) -> FastAPI:
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[_get_service] = lambda: AsyncMock()

    class _EmptyCanonicalResult:
        def scalars(self) -> "_EmptyCanonicalResult":
            return self

        def all(self) -> list[TemporalExecutionCanonicalRecord]:
            return []

    class _Session:
        async def execute(self, _stmt: object) -> _EmptyCanonicalResult:
            return _EmptyCanonicalResult()

    app.dependency_overrides[get_async_session] = lambda: _Session()
    _override_user_dependencies(app, is_superuser=True)
    app.dependency_overrides[get_temporal_client] = lambda: temporal_client
    return app


def _title_list_query(title_contains: str) -> str:
    temporal_client = _title_filter_client()
    with TestClient(_title_filter_app(temporal_client)) as test_client:
        response = test_client.get(
            "/api/executions",
            params={"source": "temporal", "titleContains": title_contains},
        )
    assert response.status_code == 200, response.text
    return temporal_client.list_workflows.call_args.kwargs["query"]


_MM_TITLE_CLAUSE_RE = re.compile(r'mm_title = "((?:[^"\\]|\\.)*)"')


def _temporal_title_match(query: str, indexed_terms: list[str]) -> bool:
    """Evaluate the generated mm_title clauses the way Temporal would.

    KeywordList ``=`` is membership. The trigram group and the whole-word
    group are OR'd; the terms inside each group are AND'd.
    """
    terms = [
        re.sub(r"\\(.)", r"\1", value) for value in _MM_TITLE_CLAUSE_RE.findall(query)
    ]
    grams = [term for term in terms if term.startswith("g:")]
    words = [term for term in terms if not term.startswith("g:")]
    indexed = set(indexed_terms)
    return bool(grams and set(grams) <= indexed) or bool(
        words and set(words) <= indexed
    )


def test_list_executions_temporal_query_title_filter_ors_trigrams_with_words() -> None:
    list_query = _title_list_query("Post-Merge Jira")

    grams = " AND ".join(
        f'mm_title = "{gram}"' for gram in title_trigrams("Post-Merge Jira")
    )
    words = 'mm_title = "post" AND mm_title = "merge" AND mm_title = "jira"'
    # The trigram group finds titles containing the text anywhere; the
    # whole-word group keeps runs indexed before trigrams existed findable.
    # The OR group is parenthesized because the builder ANDs its parts.
    assert f"(({grams}) OR ({words}))" in list_query
    assert 'mm_title = "g:t-m"' in list_query
    assert "LIKE" not in list_query


@pytest.mark.parametrize(
    ("title_contains", "title"),
    [
        ("deploy", "Deployment checks"),
        ("DEPLOYMENT CH", "Deployment checks"),
        ("post-mer", "MM-823: post-merge Jira sync"),
        ("ira sy", "MM-823: post-merge Jira sync"),
        ("MM-82", "MM-823: post-merge Jira sync"),
        ("MM-", "MM-823: post-merge Jira sync"),
        ("-82", "MM-823: post-merge Jira sync"),
        (": p", "MM-823: post-merge Jira sync"),
        ("onboard", "Onboarding flow"),
    ],
)
def test_list_executions_title_filter_matches_substrings_of_new_titles(
    title_contains: str, title: str
) -> None:
    list_query = _title_list_query(title_contains)

    assert _temporal_title_match(list_query, title_search_terms(title))
    assert not _temporal_title_match(
        list_query, title_search_terms("Unrelated release notes")
    )


def test_list_executions_title_filter_keeps_legacy_whole_word_matches() -> None:
    list_query = _title_list_query("Jira sync")
    legacy_terms = tokenize_title("MM-823: post-merge Jira sync")

    assert _temporal_title_match(list_query, legacy_terms)
    assert not _temporal_title_match(_title_list_query("ira sy"), legacy_terms)


def test_list_executions_title_filter_short_input_uses_whole_words_only() -> None:
    list_query = _title_list_query("de")

    assert 'mm_title = "de"' in list_query
    assert "g:" not in list_query
    assert _temporal_title_match(list_query, title_search_terms("Deploy de app"))
    assert not _temporal_title_match(list_query, title_search_terms("Deployment"))


@pytest.mark.parametrize("title_contains", ["-", " #! "])
def test_list_executions_title_filter_short_punctuation_matches_nothing(
    title_contains: str,
) -> None:
    list_query = _title_list_query(title_contains)

    # No whole word and no trigram exists, so the filter cannot match a title;
    # it must not error either.
    assert "(mm_title IS NULL AND mm_title IS NOT NULL)" in list_query


def test_list_executions_title_filter_accepts_punctuation_only_input() -> None:
    list_query = _title_list_query("!!!")

    assert '(mm_title = "g:!!!")' in list_query
    assert _temporal_title_match(list_query, title_search_terms("Ship it!!!"))


def test_list_executions_title_filter_escapes_quotes_in_trigrams() -> None:
    list_query = _title_list_query('say "hi"')

    assert 'mm_title = "g: \\"h"' in list_query
    assert _temporal_title_match(list_query, title_search_terms('We say "hi" daily'))


def test_list_executions_title_filter_drops_trigram_false_positives() -> None:
    def _workflow(workflow_id: str, title: str, mm_title: list[str]) -> SimpleNamespace:
        async def _memo() -> dict[str, object]:
            return {"title": title, "summary": title}

        return SimpleNamespace(
            id=workflow_id,
            run_id=f"run-{workflow_id}",
            namespace="default",
            workflow_type="MoonMind.UserWorkflow",
            status="COMPLETED",
            start_time=datetime(2026, 4, 4, 18, 0, tzinfo=UTC),
            close_time=datetime(2026, 4, 4, 18, 5, tzinfo=UTC),
            execution_time=None,
            search_attributes={
                "mm_state": "completed",
                "mm_owner_id": "system",
                "mm_owner_type": "system",
                "mm_entry": "run",
                "mm_title": mm_title,
            },
            memo=_memo,
        )

    page = [
        _workflow(
            "wf-match", "Post merge cleanup", title_search_terms("Post merge cleanup")
        ),
        # Every trigram of "post merge" and both of its words are present, but
        # the text itself is not: a trigram false positive.
        _workflow(
            "wf-false-positive",
            "post mortem merge",
            title_search_terms("post mortem merge"),
        ),
        # Indexed before trigrams existed: found by its whole words.
        _workflow(
            "wf-legacy",
            "Merge and post results",
            tokenize_title("Merge and post results"),
        ),
        # Indexed before trigrams existed, but missing a typed word.
        _workflow("wf-legacy-miss", "Post results", tokenize_title("Post results")),
    ]
    temporal_client = _title_filter_client(page)

    with TestClient(_title_filter_app(temporal_client)) as test_client:
        response = test_client.get(
            "/api/executions",
            params={"source": "temporal", "titleContains": "POST Merge"},
        )

    assert response.status_code == 200, response.text
    list_query = temporal_client.list_workflows.call_args.kwargs["query"]
    assert _temporal_title_match(list_query, title_search_terms("post mortem merge"))
    assert sorted(item["workflowId"] for item in response.json()["items"]) == [
        "wf-legacy",
        "wf-match",
    ]


def test_list_executions_temporal_query_uses_workflow_id_prefix_filter() -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    app.dependency_overrides[_get_service] = lambda: mock_service
    _override_user_dependencies(app, is_superuser=True)

    class _WorkflowIterator:
        current_page: list[object] = []
        next_page_token: bytes | None = None

        async def fetch_next_page(self) -> None:
            return None

    temporal_client = SimpleNamespace(
        count_workflows=AsyncMock(return_value=SimpleNamespace(count=0)),
        list_workflows=Mock(return_value=_WorkflowIterator()),
    )
    app.dependency_overrides[get_temporal_client] = lambda: temporal_client

    with TestClient(app) as test_client:
        response = test_client.get(
            "/api/executions",
            params={
                "source": "temporal",
                "workflowIdContains": "wf-",
                "sort": "workflowId",
            },
        )

    assert response.status_code == 200
    list_query = temporal_client.list_workflows.call_args.kwargs["query"]
    assert 'WorkflowId STARTS_WITH "wf-"' in list_query
    assert list_query.endswith("ORDER BY WorkflowId DESC")


def test_execution_sort_fields_do_not_expose_task_id_alias() -> None:
    from api_service.api.routers import executions as executions_module

    assert "workflowId" in executions_module._EXECUTION_SORT_FIELDS
    assert "taskId" not in executions_module._EXECUTION_SORT_FIELDS

def test_list_executions_temporal_query_rejects_invalid_filter_bounds() -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    app.dependency_overrides[_get_service] = lambda: mock_service
    _override_user_dependencies(app, is_superuser=True)
    temporal_client = SimpleNamespace(count_workflows=AsyncMock(), list_workflows=Mock())
    app.dependency_overrides[get_temporal_client] = lambda: temporal_client

    with TestClient(app) as test_client:
        invalid_blank = test_client.get(
            "/api/executions",
            params={
                "source": "temporal",
                "scheduledBlank": "maybe",
            },
        )
        invalid_range = test_client.get(
            "/api/executions",
            params={
                "source": "temporal",
                "createdFrom": "2026-05-06",
                "createdTo": "2026-05-01",
            },
        )
        invalid_updated_range = test_client.get(
            "/api/executions",
            params={
                "source": "temporal",
                "updatedFrom": "2026-05-06",
                "updatedTo": "2026-05-01",
            },
        )
        invalid_sort = test_client.get(
            "/api/executions",
            params={"source": "temporal", "sort": "workflowType"},
        )

    assert invalid_blank.status_code == 422
    assert invalid_blank.json()["detail"]["code"] == "invalid_execution_query"
    assert "include, exclude" in invalid_blank.json()["detail"]["message"]
    assert invalid_range.status_code == 422
    assert "createdFrom must be before or equal to createdTo" in invalid_range.json()["detail"]["message"]
    assert invalid_updated_range.status_code == 422
    assert "updatedFrom must be before or equal to updatedTo" in invalid_updated_range.json()["detail"]["message"]
    assert invalid_sort.status_code == 422
    assert "sort must be one of" in invalid_sort.json()["detail"]["message"]
    temporal_client.count_workflows.assert_not_called()


def test_list_executions_temporal_query_validates_progress_filters() -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    app.dependency_overrides[_get_service] = lambda: mock_service
    _override_user_dependencies(app, is_superuser=True)
    temporal_client = SimpleNamespace(count_workflows=AsyncMock(), list_workflows=Mock())
    app.dependency_overrides[get_temporal_client] = lambda: temporal_client

    with TestClient(app) as test_client:
        contradictory_bucket = test_client.get(
            "/api/executions",
            params={
                "source": "temporal",
                "progressBucketIn": "in_progress",
                "progressBucketNotIn": "complete",
            },
        )
        invalid_percent = test_client.get(
            "/api/executions",
            params={
                "source": "temporal",
                "progressPctFrom": "75",
                "progressPctTo": "25",
            },
        )
        invalid_signal = test_client.get(
            "/api/executions",
            params={"source": "temporal", "progressSignalIn": "awaitingExternal"},
        )

    assert contradictory_bucket.status_code == 422
    assert contradictory_bucket.json()["detail"]["message"] == (
        "Cannot combine progressBucketIn and progressBucketNotIn."
    )
    assert invalid_percent.status_code == 422
    assert (
        "progressPctFrom must be before or equal to progressPctTo"
        in invalid_percent.json()["detail"]["message"]
    )
    assert invalid_signal.status_code == 422
    assert (
        "progressSignalIn must use supported values"
        in invalid_signal.json()["detail"]["message"]
    )
    temporal_client.count_workflows.assert_not_called()


def test_list_executions_source_temporal_filters_and_sorts_progress_from_bounded_summary() -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    app.dependency_overrides[_get_service] = lambda: mock_service

    class _EmptyCanonicalResult:
        def scalars(self) -> "_EmptyCanonicalResult":
            return self

        def all(self) -> list[TemporalExecutionCanonicalRecord]:
            return []

    class _Session:
        async def execute(self, _stmt: object) -> _EmptyCanonicalResult:
            return _EmptyCanonicalResult()

    app.dependency_overrides[get_async_session] = lambda: _Session()
    _override_user_dependencies(app, is_superuser=True)

    def _workflow(
        workflow_id: str,
        title: str,
        progress: dict[str, object] | None,
    ) -> SimpleNamespace:
        async def _memo() -> dict[str, object]:
            return {
                "title": title,
                "summary": title,
                **({"progress": progress} if progress is not None else {}),
            }

        return SimpleNamespace(
            id=workflow_id,
            run_id=f"run-{workflow_id}",
            namespace="default",
            workflow_type="MoonMind.UserWorkflow",
            status="COMPLETED",
            start_time=datetime(2026, 4, 4, 18, 0, tzinfo=UTC),
            close_time=datetime(2026, 4, 4, 18, 5, tzinfo=UTC),
            execution_time=None,
            search_attributes={
                "mm_state": "completed",
                "mm_owner_id": "system",
                "mm_owner_type": "system",
                "mm_entry": "run",
            },
            memo=_memo,
        )

    high = _workflow(
        "wf-high",
        "High progress",
        {
            "total": 4,
            "pending": 0,
            "ready": 0,
            "completed": 3,
            "failed": 1,
            "executing": 0,
            "awaitingExternal": 0,
            "reviewing": 0,
            "skipped": 0,
            "canceled": 0,
            "currentStepTitle": "Run tests",
            "updatedAt": "2026-04-04T18:11:15Z",
        },
    )
    low = _workflow(
        "wf-low",
        "Low progress",
        {
            "total": 4,
            "pending": 0,
            "ready": 0,
            "completed": 1,
            "failed": 0,
            "executing": 1,
            "awaitingExternal": 0,
            "reviewing": 0,
            "skipped": 0,
            "canceled": 0,
            "currentStepTitle": "Implement",
            "updatedAt": "2026-04-04T18:09:15Z",
        },
    )
    blank = _workflow("wf-blank", "Blank progress", None)

    class _WorkflowIterator:
        current_page = [low, blank, high]
        next_page_token: bytes | None = None

        async def fetch_next_page(self) -> None:
            return None

    progress_by_workflow_id = {
        "wf-high": {
            "total": 4,
            "pending": 0,
            "ready": 0,
            "completed": 3,
            "failed": 1,
            "executing": 0,
            "awaitingExternal": 0,
            "reviewing": 0,
            "skipped": 0,
            "canceled": 0,
            "currentStepTitle": "Run tests",
            "updatedAt": "2026-04-04T18:11:15Z",
        },
        "wf-low": {
            "total": 4,
            "pending": 0,
            "ready": 0,
            "completed": 1,
            "failed": 0,
            "executing": 1,
            "awaitingExternal": 0,
            "reviewing": 0,
            "skipped": 0,
            "canceled": 0,
            "currentStepTitle": "Implement",
            "updatedAt": "2026-04-04T18:09:15Z",
        },
        "wf-blank": None,
    }

    def _workflow_handle(workflow_id: str) -> _QueryHandle:
        return _QueryHandle(progress=progress_by_workflow_id[workflow_id])

    temporal_client = SimpleNamespace(
        count_workflows=AsyncMock(return_value=SimpleNamespace(count=3)),
        list_workflows=Mock(return_value=_WorkflowIterator()),
        get_workflow_handle=Mock(side_effect=_workflow_handle),
    )
    app.dependency_overrides[get_temporal_client] = lambda: temporal_client

    with TestClient(app) as test_client:
        response = test_client.get(
            "/api/executions",
            params={
                "source": "temporal",
                "ownerType": "system",
                "progressPctFrom": "25",
                "progressPctTo": "100",
                "progressSignalIn": "has_failed_steps",
                "progressStepTitleContains": "tests",
                "sort": "progressPct",
                "sortDir": "desc",
            },
        )

    assert response.status_code == 200
    body = response.json()
    assert [item["workflowId"] for item in body["items"]] == ["wf-high"]
    # MoonLadderStudios/MoonMind#3947: progress filters apply post-fetch and
    # progress sort is client-side — neither reaches the upstream query, and no
    # count RPC is issued.
    list_query = temporal_client.list_workflows.call_args.kwargs["query"]
    assert "progress" not in list_query
    assert "ORDER BY" not in list_query
    temporal_client.count_workflows.assert_not_awaited()


def test_list_executions_source_temporal_hydrates_live_progress_by_default() -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    app.dependency_overrides[_get_service] = lambda: mock_service

    class _EmptyCanonicalResult:
        def scalars(self) -> "_EmptyCanonicalResult":
            return self

        def all(self) -> list[TemporalExecutionCanonicalRecord]:
            return []

    class _Session:
        async def execute(self, _stmt: object) -> _EmptyCanonicalResult:
            return _EmptyCanonicalResult()

    app.dependency_overrides[get_async_session] = lambda: _Session()
    _override_user_dependencies(app, is_superuser=True)

    async def _memo():
        return {
            "title": "Live workflow",
            "summary": "Running tests.",
        }

    workflow = SimpleNamespace(
        id="mm:wf-live",
        run_id="run-temporal",
        namespace="default",
        workflow_type="MoonMind.UserWorkflow",
        status="RUNNING",
        start_time=datetime(2026, 4, 4, 18, 0, tzinfo=UTC),
        close_time=None,
        execution_time=None,
        search_attributes={
            "mm_state": "executing",
            "mm_owner_id": "system",
            "mm_owner_type": "system",
            "mm_entry": "run",
        },
        memo=_memo,
    )

    class _WorkflowIterator:
        current_page = [workflow]
        next_page_token: bytes | None = None

        async def fetch_next_page(self) -> None:
            return None

    temporal_client = _override_query_client(
        app,
        progress={
            "total": 3,
            "pending": 0,
            "ready": 0,
            "executing": 1,
            "awaitingExternal": 0,
            "reviewing": 0,
            "completed": 2,
            "failed": 0,
            "skipped": 0,
            "canceled": 0,
            "currentStepTitle": "Run tests",
            "updatedAt": "2026-04-04T18:11:15Z",
            "runId": "run-live",
        },
    )
    temporal_client.count_workflows = AsyncMock(return_value=SimpleNamespace(count=1))
    temporal_client.list_workflows = Mock(return_value=_WorkflowIterator())

    with TestClient(app) as test_client:
        response = test_client.get(
            "/api/executions",
            params={"source": "temporal", "ownerType": "system"},
        )

    assert response.status_code == 200
    item = response.json()["items"][0]
    assert item["workflowId"] == "mm:wf-live"
    assert item["runId"] == "run-live"
    assert item["progress"]["currentStepTitle"] == "Run tests"
    assert item["progress"]["completed"] == 2
    assert item["progress"]["total"] == 3
    temporal_client.get_workflow_handle.assert_called_once_with("mm:wf-live")


def test_list_executions_source_temporal_hydrates_live_progress_concurrently() -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    app.dependency_overrides[_get_service] = lambda: mock_service

    class _EmptyCanonicalResult:
        def scalars(self) -> "_EmptyCanonicalResult":
            return self

        def all(self) -> list[TemporalExecutionCanonicalRecord]:
            return []

    class _Session:
        async def execute(self, _stmt: object) -> _EmptyCanonicalResult:
            return _EmptyCanonicalResult()

    app.dependency_overrides[get_async_session] = lambda: _Session()
    _override_user_dependencies(app, is_superuser=True)

    async def _memo():
        return {
            "title": "Live workflow",
            "summary": "Running tests.",
        }

    def _workflow(workflow_id: str) -> SimpleNamespace:
        return SimpleNamespace(
            id=workflow_id,
            run_id=f"run-{workflow_id}",
            namespace="default",
            workflow_type="MoonMind.UserWorkflow",
            status="RUNNING",
            start_time=datetime(2026, 4, 4, 18, 0, tzinfo=UTC),
            close_time=None,
            execution_time=None,
            search_attributes={
                "mm_state": "executing",
                "mm_owner_id": "system",
                "mm_owner_type": "system",
                "mm_entry": "run",
            },
            memo=_memo,
        )

    class _WorkflowIterator:
        current_page = [_workflow("mm:wf-one"), _workflow("mm:wf-two")]
        next_page_token: bytes | None = None

        async def fetch_next_page(self) -> None:
            return None

    active_queries = 0
    max_active_queries = 0

    class _ConcurrentQueryHandle:
        def __init__(self, workflow_id: str) -> None:
            self._workflow_id = workflow_id

        async def query(self, name: str) -> dict[str, object]:
            nonlocal active_queries, max_active_queries
            assert name == "get_progress"
            active_queries += 1
            max_active_queries = max(max_active_queries, active_queries)
            try:
                await asyncio.sleep(0)
                return {
                    "total": 2,
                    "pending": 0,
                    "ready": 0,
                    "executing": 1,
                    "awaitingExternal": 0,
                    "reviewing": 0,
                    "completed": 1,
                    "failed": 0,
                    "skipped": 0,
                    "canceled": 0,
                    "currentStepTitle": self._workflow_id,
                    "updatedAt": "2026-04-04T18:11:15Z",
                    "runId": f"live-{self._workflow_id}",
                }
            finally:
                active_queries -= 1

    temporal_client = SimpleNamespace(
        count_workflows=AsyncMock(return_value=SimpleNamespace(count=2)),
        list_workflows=Mock(return_value=_WorkflowIterator()),
        get_workflow_handle=Mock(
            side_effect=lambda workflow_id: _ConcurrentQueryHandle(workflow_id)
        ),
    )
    app.dependency_overrides[get_temporal_client] = lambda: temporal_client

    with TestClient(app) as test_client:
        response = test_client.get(
            "/api/executions",
            params={"source": "temporal", "ownerType": "system"},
        )

    assert response.status_code == 200
    items = response.json()["items"]
    assert [item["runId"] for item in items] == ["live-mm:wf-one", "live-mm:wf-two"]
    assert max_active_queries == 2


def test_list_executions_source_temporal_hydrates_live_progress_for_filters() -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    app.dependency_overrides[_get_service] = lambda: mock_service

    class _EmptyCanonicalResult:
        def scalars(self) -> "_EmptyCanonicalResult":
            return self

        def all(self) -> list[TemporalExecutionCanonicalRecord]:
            return []

    class _Session:
        async def execute(self, _stmt: object) -> _EmptyCanonicalResult:
            return _EmptyCanonicalResult()

    app.dependency_overrides[get_async_session] = lambda: _Session()
    _override_user_dependencies(app, is_superuser=True)

    async def _memo():
        return {
            "title": "Live workflow",
            "summary": "Running tests.",
        }

    workflow = SimpleNamespace(
        id="mm:wf-live",
        run_id="run-temporal",
        namespace="default",
        workflow_type="MoonMind.UserWorkflow",
        status="RUNNING",
        start_time=datetime(2026, 4, 4, 18, 0, tzinfo=UTC),
        close_time=None,
        execution_time=None,
        search_attributes={
            "mm_state": "executing",
            "mm_owner_id": "system",
            "mm_owner_type": "system",
            "mm_entry": "run",
        },
        memo=_memo,
    )

    class _WorkflowIterator:
        current_page = [workflow]
        next_page_token: bytes | None = None

        async def fetch_next_page(self) -> None:
            return None

    temporal_client = _override_query_client(
        app,
        progress={
            "total": 3,
            "pending": 0,
            "ready": 0,
            "executing": 1,
            "awaitingExternal": 0,
            "reviewing": 0,
            "completed": 2,
            "failed": 0,
            "skipped": 0,
            "canceled": 0,
            "currentStepTitle": "Run tests",
            "updatedAt": "2026-04-04T18:11:15Z",
            "runId": "run-live",
        },
    )
    temporal_client.count_workflows = AsyncMock(return_value=SimpleNamespace(count=1))
    temporal_client.list_workflows = Mock(return_value=_WorkflowIterator())

    with TestClient(app) as test_client:
        response = test_client.get(
            "/api/executions",
            params={
                "source": "temporal",
                "ownerType": "system",
                "progressPctFrom": "50",
                "progressStepTitleContains": "tests",
            },
        )

    assert response.status_code == 200
    items = response.json()["items"]
    assert [item["workflowId"] for item in items] == ["mm:wf-live"]
    assert items[0]["runId"] == "run-live"
    assert items[0]["progress"]["currentStepTitle"] == "Run tests"
    temporal_client.get_workflow_handle.assert_called_once_with("mm:wf-live")


def test_execution_facets_exclude_requested_facet_filter_and_keep_workflow_scope() -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    app.dependency_overrides[_get_service] = lambda: mock_service
    _override_user_dependencies(app, is_superuser=False)

    async def _memo():
        return {}

    workflow = SimpleNamespace(
        search_attributes={
            "mm_target_runtime": ["claude_code"],
            "mm_state": "executing",
        },
        memo=_memo,
    )

    class _WorkflowIterator:
        current_page = [workflow]
        next_page_token: bytes | None = None

        async def fetch_next_page(self) -> None:
            return None

    temporal_client = SimpleNamespace(
        operator_service=SimpleNamespace(
            list_search_attributes=AsyncMock(
                return_value=SimpleNamespace(
                    custom_attributes={
                        "mm_target_runtime": SimpleNamespace(type=_TARGET_SEARCH_ATTRIBUTE_TYPE),
                    }
                )
            )
        ),
        count_workflows=AsyncMock(
            side_effect=[SimpleNamespace(count=7), SimpleNamespace(count=0)]
        ),
        list_workflows=Mock(return_value=_WorkflowIterator()),
    )
    app.dependency_overrides[get_temporal_client] = lambda: temporal_client

    with TestClient(app) as test_client:
        response = test_client.get(
            "/api/executions/facets",
            params={
                "source": "temporal",
                "facet": "targetRuntime",
                "stateIn": "executing",
                "targetRuntimeIn": "codex_cli",
            },
        )

    assert response.status_code == 200
    base_query = temporal_client.list_workflows.call_args.kwargs["query"]
    assert 'WorkflowType="MoonMind.UserWorkflow"' in base_query
    assert 'mm_entry="user_workflow"' in base_query
    # Single-user (#4351): facet queries are instance-wide; no human-owner
    # scoping is injected for the admitted operator.
    assert "mm_owner_id" not in base_query
    assert 'mm_state="executing"' in base_query
    assert "mm_target_runtime" not in base_query
    body = response.json()
    assert body["facet"] == "targetRuntime"
    assert body["items"] == [{"value": "claude_code", "label": "Claude Code", "count": 7}]
    assert body["blankCount"] == 0
    assert body["source"] == "authoritative"


def test_execution_status_facet_counts_static_status_values_with_workflow_scope() -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    app.dependency_overrides[_get_service] = lambda: mock_service
    _override_user_dependencies(app, is_superuser=False)
    temporal_client = SimpleNamespace(
        count_workflows=AsyncMock(return_value=SimpleNamespace(count=1)),
        list_workflows=Mock(),
    )
    app.dependency_overrides[get_temporal_client] = lambda: temporal_client

    with TestClient(app) as test_client:
        response = test_client.get(
            "/api/executions/facets",
            params={"source": "temporal", "facet": "status", "pageSize": 2},
        )

    assert response.status_code == 200
    body = response.json()
    assert body["items"] == [
        {"value": "scheduled", "label": "Scheduled", "count": 1},
        {"value": "initializing", "label": "Initializing", "count": 1},
    ]
    first_count_query = temporal_client.count_workflows.await_args_list[0].kwargs["query"]
    assert 'WorkflowType="MoonMind.UserWorkflow"' in first_count_query
    assert 'mm_entry="user_workflow"' in first_count_query
    # Single-user (#4351): instance-wide facet counts; no human-owner filter.
    assert "mm_owner_id" not in first_count_query
    assert body["truncated"] is True


@pytest.mark.parametrize("state", ["canceled", "failed", "executing"])
def test_execution_status_facet_count_agrees_with_list_state_filter(state: str) -> None:
    """A canceled or terminated workflow keeps the non-terminal ``mm_state``
    it last published, so counting raw ``mm_state`` reported "Canceled: 0"
    while ``state=canceled`` listed every canceled workflow. Each status count
    must use the same effective-state clause the list filter sends."""

    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    app.dependency_overrides[_get_service] = lambda: mock_service
    app.dependency_overrides[get_async_session] = _empty_session_override
    _override_user_dependencies(app, is_superuser=False)

    class _WorkflowIterator:
        current_page: list[object] = []
        next_page_token: bytes | None = None

        async def fetch_next_page(self) -> None:
            return None

    temporal_client = SimpleNamespace(
        count_workflows=AsyncMock(return_value=SimpleNamespace(count=1)),
        list_workflows=Mock(return_value=_WorkflowIterator()),
    )
    app.dependency_overrides[get_temporal_client] = lambda: temporal_client

    with TestClient(app) as test_client:
        facet_response = test_client.get(
            "/api/executions/facets",
            params={"source": "temporal", "facet": "status", "pageSize": 50},
        )
        list_response = test_client.get(
            "/api/executions",
            params={"source": "temporal", "state": state},
        )

    assert facet_response.status_code == 200
    assert list_response.status_code == 200
    facet_values = [item["value"] for item in facet_response.json()["items"]]
    count_queries = [
        call.kwargs["query"] for call in temporal_client.count_workflows.await_args_list
    ]
    facet_query = dict(zip(facet_values, count_queries, strict=True))[state]
    list_query = temporal_client.list_workflows.call_args.kwargs["query"]
    assert facet_query == list_query


def test_execution_status_facet_supports_real_pagination() -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    app.dependency_overrides[_get_service] = lambda: mock_service
    _override_user_dependencies(app, is_superuser=False)
    temporal_client = SimpleNamespace(
        count_workflows=AsyncMock(return_value=SimpleNamespace(count=1)),
        list_workflows=Mock(),
    )
    app.dependency_overrides[get_temporal_client] = lambda: temporal_client

    with TestClient(app) as test_client:
        first_page = test_client.get(
            "/api/executions/facets",
            params={"source": "temporal", "facet": "status", "pageSize": 2},
        )
        second_page = test_client.get(
            "/api/executions/facets",
            params={
                "source": "temporal",
                "facet": "status",
                "pageSize": 2,
                "nextPageToken": first_page.json()["nextPageToken"],
            },
        )

    assert first_page.status_code == 200
    assert first_page.json()["nextPageToken"] == base64.b64encode(b"2").decode("utf-8")
    assert second_page.status_code == 200
    assert second_page.json()["items"] == [
        {
            "value": "waiting_on_dependencies",
            "label": "Waiting On Dependencies",
            "count": 1,
        },
        {"value": "planning", "label": "Planning", "count": 1},
    ]
    assert second_page.json()["nextPageToken"] == base64.b64encode(b"4").decode("utf-8")
    temporal_client.list_workflows.assert_not_called()

def test_execution_facets_reject_malformed_next_page_token() -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    app.dependency_overrides[_get_service] = lambda: mock_service
    _override_user_dependencies(app, is_superuser=False)
    temporal_client = SimpleNamespace(
        count_workflows=AsyncMock(return_value=SimpleNamespace(count=0)),
        list_workflows=Mock(),
    )
    app.dependency_overrides[get_temporal_client] = lambda: temporal_client

    with TestClient(app) as test_client:
        response = test_client.get(
            "/api/executions/facets",
            params={
                "source": "temporal",
                "facet": "targetRuntime",
                "nextPageToken": "not base64",
            },
        )

    assert response.status_code == 422
    assert response.json()["detail"] == {
        "code": "invalid_execution_query",
        "message": "nextPageToken must be a valid base64 token.",
    }
    temporal_client.list_workflows.assert_not_called()

def test_list_executions_accepts_owner_type_filter_for_operator() -> None:
    # Single-user (#4351): owner filters are provenance selectors, never
    # 403 gates; the admitted operator lists every instance execution.
    temporal_client = _dashboard_list_temporal_client([])
    app, _service, _session = _dashboard_list_app(temporal_client, is_superuser=False)

    with TestClient(app) as test_client:
        response = test_client.get("/api/executions", params={"ownerType": "system"})

    assert response.status_code == 200
    query = temporal_client.list_workflows.call_args.kwargs["query"]
    assert 'mm_owner_type="system"' in query

def test_step_ledger_contract_models_serialize_using_public_aliases() -> None:
    progress = ExecutionProgressModel.model_validate(
        {
            "total": 1,
            "pending": 0,
            "ready": 0,
            "executing": 0,
            "awaitingExternal": 0,
            "reviewing": 0,
            "completed": 1,
            "failed": 0,
            "skipped": 0,
            "canceled": 0,
            "currentStepTitle": "Prepare workspace",
            "updatedAt": "2026-04-07T12:00:00Z",
        }
    )
    snapshot = StepLedgerSnapshotModel.model_validate(
        {
            "workflowId": "wf-1",
            "runId": "run-1",
            "runScope": "latest",
            "steps": [
                {
                    "logicalStepId": "prepare",
                    "order": 1,
                    "title": "Prepare workspace",
                    "tool": {"type": "skill", "name": "repo.prepare"},
                    "dependsOn": [],
                    "status": "completed",
                    "waitingReason": None,
                    "attentionRequired": False,
                    "attempt": 1,
                    "startedAt": "2026-04-07T12:00:00Z",
                    "updatedAt": "2026-04-07T12:00:00Z",
                    "summary": "Workspace prepared",
                    "checks": [],
                    "refs": {
                        "childWorkflowId": None,
                        "childRunId": None,
                        "agentRunId": None,
                    },
                    "artifacts": {
                        "outputSummary": None,
                        "outputPrimary": None,
                        "runtimeStdout": None,
                        "runtimeStderr": None,
                        "runtimeMergedLogs": None,
                        "runtimeDiagnostics": None,
                        "providerSnapshot": None,
                    },
                    "lastError": None,
                }
            ],
        }
    )

    assert progress.model_dump(by_alias=True, mode="json")["awaitingExternal"] == 0
    dumped_snapshot = snapshot.model_dump(by_alias=True, mode="json")
    assert dumped_snapshot["runScope"] == "latest"
    assert dumped_snapshot["steps"][0]["logicalStepId"] == "prepare"

def test_list_executions_passes_no_implicit_owner_for_operator() -> None:
    # Single-user (#4351): unfiltered lists are instance-wide; the caller's
    # own id is no longer injected as an implicit ownership scope.
    temporal_client = _dashboard_list_temporal_client([])
    app, _service, _session = _dashboard_list_app(temporal_client, is_superuser=False)

    with TestClient(app) as test_client:
        response = test_client.get("/api/executions")

    assert response.status_code == 200
    query = temporal_client.list_workflows.call_args.kwargs["query"]
    assert "mm_owner_id" not in query
    assert "mm_owner_type" not in query

def test_list_executions_passes_explicit_owner_filter_for_operator() -> None:
    # Single-user (#4351): an explicit ownerType passes through as a
    # provenance selector without injecting the caller's own id.
    temporal_client = _dashboard_list_temporal_client([])
    app, _service, _session = _dashboard_list_app(temporal_client, is_superuser=False)

    with TestClient(app) as test_client:
        response = test_client.get("/api/executions", params={"ownerType": "user"})

    assert response.status_code == 200
    query = temporal_client.list_workflows.call_args.kwargs["query"]
    assert 'mm_owner_type="user"' in query
    assert "mm_owner_id" not in query

@pytest.mark.parametrize("capability_location", ["root", "tool", "skill"])
def test_create_task_shaped_execution_rejects_invalid_required_capabilities(
    capability_location: str,
) -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    app.dependency_overrides[_get_service] = lambda: mock_service
    app.dependency_overrides[get_async_session] = lambda: _artifact_session([])
    _override_temporal_client(app)
    _override_user_dependencies(app, is_superuser=False)
    workflow_payload = {"instructions": "Ship the Temporal integration."}
    payload = {"workflow": workflow_payload}
    if capability_location == "root":
        payload["requiredCapabilities"] = 1
    else:
        workflow_payload[capability_location] = {
            "name": "auto",
            "requiredCapabilities": 1,
        }

    with TestClient(app) as test_client:
        response = test_client.post(
            "/api/executions",
            json={
                "type": "workflow",
                "payload": payload,
            },
        )

    assert response.status_code == 422
    field = "payload" if capability_location == "root" else "payload.workflow.tool"
    assert response.json()["detail"]["message"] == (
        f"{field}.requiredCapabilities must be a JSON array of strings."
    )
    mock_service.create_execution.assert_not_awaited()

def test_create_task_shaped_execution_rejects_missing_task_payload(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client

    response = test_client.post(
        "/api/executions",
        json={"type": "task", "payload": {"repository": "Moon/Mind"}},
    )

    assert response.status_code == 422
    assert (
        response.json()["detail"]["message"]
        == "Task-shaped Temporal submit requests require payload.task."
    )
    service.create_execution.assert_not_awaited()


def test_create_task_shaped_execution_rejects_missing_workflow_payload(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client

    response = test_client.post(
        "/api/executions",
        json={"type": "workflow", "payload": {"repository": "Moon/Mind"}},
    )

    assert response.status_code == 422
    assert (
        response.json()["detail"]["message"]
        == "Workflow-shaped Temporal submit requests require payload.workflow."
    )
    service.create_execution.assert_not_awaited()


def test_create_workflow_execution_rejects_task_template_version(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "workflow": {
                    "instructions": "Run MM-916 preset submission.",
                    "taskTemplate": {
                        "slug": "jira-implement",
                        "version": "1",
                    },
                }
            },
        },
    )

    assert response.status_code == 422
    assert "semantic versions" in response.json()["detail"]["message"]
    service.create_execution.assert_not_awaited()


def test_create_workflow_execution_rejects_applied_template_version(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "workflow": {
                    "instructions": "Run MM-916 applied preset submission.",
                    "appliedStepTemplates": [
                        {
                            "slug": "jira-implement",
                            "version": "1",
                        }
                    ],
                }
            },
        },
    )

    assert response.status_code == 422
    assert "semantic versions" in response.json()["detail"]["message"]
    service.create_execution.assert_not_awaited()


def test_create_workflow_execution_rejects_tool_version(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "workflow": {
                    "instructions": "Run MM-916 tool submission.",
                    "tool": {
                        "type": "skill",
                        "name": "pr-resolver",
                        "version": "1",
                    },
                }
            },
        },
    )

    assert response.status_code == 422
    assert "semantic versions" in response.json()["detail"]["message"]
    service.create_execution.assert_not_awaited()


def test_create_workflow_execution_rejects_skill_version(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "workflow": {
                    "instructions": "Run MM-916 skill submission.",
                    "skill": {
                        "name": "pr-resolver",
                        "version": "1",
                    },
                }
            },
        },
    )

    assert response.status_code == 422
    assert "semantic versions" in response.json()["detail"]["message"]
    service.create_execution.assert_not_awaited()


def test_create_workflow_execution_rejects_versions_from_all_capability_selectors(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "repository": "MoonLadderStudios/MoonMind",
                "workflow": {
                    "instructions": "Run pr-resolver for PR 2680.",
                    "tool": {
                        "type": "skill",
                        "name": "pr-resolver",
                        "version": "1.0.0",
                        "inputs": {"pr": "2680"},
                    },
                    "skills": {
                        "include": [
                            {"name": "pr-resolver", "version": "1.0.0"},
                        ],
                    },
                    "taskTemplate": {
                        "slug": "jira-implement",
                        "presetVersion": "1.0.0",
                    },
                    "presetSchedule": {
                        "presetSlug": "jira-implement",
                        "version": "1.0.0",
                    },
                    "authoredPresets": [
                        {
                            "presetSlug": "jira-implement",
                            "presetVersion": "1.0.0",
                        },
                    ],
                    "appliedStepTemplates": [
                        {
                            "slug": "jira-implement",
                            "version": "1.0.0",
                            "composition": {
                                "includes": [
                                    {
                                        "presetSlug": "quality-checks",
                                        "presetVersion": "1.0.0",
                                    }
                                ],
                            },
                        }
                    ],
                    "steps": [
                        {
                            "id": "test",
                            "type": "tool",
                            "instructions": "Run tests.",
                            "tool": {
                                "id": "repo.run_tests",
                                "toolVersion": "1.0.0",
                                "inputs": {"target": "unit"},
                            },
                        },
                        {
                            "id": "fix",
                            "type": "skill",
                            "instructions": "Fix CI.",
                            "skill": {
                                "id": "fix-ci",
                                "skillVersion": "1.0.0",
                                "args": {"pr": "2680"},
                            },
                        },
                    ],
                },
            },
        },
    )

    assert response.status_code == 422
    assert "semantic versions" in response.json()["detail"]["message"]
    service.create_execution.assert_not_awaited()


def test_create_task_shaped_execution_rejects_more_than_10_dependencies(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client
    
    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "workflow": {
                    "instructions": "Ship the Temporal integration.",
                    "dependsOn": [f"dep-{i}" for i in range(11)]
                },
            },
        },
    )

    assert response.status_code == 422
    assert "payload.workflow.dependsOn can have a maximum of 10 items" in response.json()["detail"]["message"]
    service.create_execution.assert_not_awaited()

def test_create_task_shaped_execution_rejects_more_than_50_steps(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client

    steps = [{"title": f"Step {i}", "instructions": f"Do step {i}."} for i in range(51)]
    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "workflow": {
                    "instructions": "Too many steps.",
                    "steps": steps,
                },
            },
        },
    )

    assert response.status_code == 422
    assert "payload.workflow.steps can have a maximum of 50 items" in response.json()["detail"]["message"]
    service.create_execution.assert_not_awaited()

def test_create_task_shaped_execution_rejects_explicit_skill_step_without_skill_payload(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    """MM-569: explicit `type: skill` steps must require a skill sub-payload."""
    test_client, service, _user = client

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "workflow": {
                    "instructions": "Run a skill step without a payload.",
                    "steps": [
                        {
                            "id": "missing-skill",
                            "title": "Missing skill payload",
                            "type": "skill",
                        }
                    ],
                },
            },
        },
    )

    assert response.status_code == 422
    assert (
        "payload.workflow.steps[0].skill is required for Skill steps"
        in response.json()["detail"]["message"]
    )
    service.create_execution.assert_not_awaited()


def test_create_execution_rejects_retired_vector_retrieval(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MoonLadderStudios/MoonMind#4105: explicit rag/followUp fail before scheduling."""
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()

    async def _identity_validate_skill_step_inputs(*, initial_parameters, **_kwargs):
        return SimpleNamespace(
            valid=True,
            parameters=initial_parameters,
            error_dicts=lambda: [],
        )

    monkeypatch.setattr(
        "api_service.api.routers.executions.validate_skill_step_inputs",
        _identity_validate_skill_step_inputs,
    )

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "rag": {"collections": ["docs"], "allowStale": True},
                "followUpRetrieval": {
                    "enabled": True,
                    "collections": ["repo", "docs"],
                    "topK": 6,
                },
                "workflow": {
                    "instructions": "Run with context retrieval authoring.",
                    "steps": [
                        {
                            "id": "step-1",
                            "title": "Step",
                            "type": "skill",
                            "skill": {
                                "id": "noop",
                                "inputs": {},
                                "inputContractDigest": "sha256:saved",
                            },
                        }
                    ],
                },
            },
        },
    )

    assert response.status_code == 422, response.text
    assert "4105" in response.text
    service.create_execution.assert_not_awaited()


def test_create_execution_absent_vector_fields_admitted(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MoonLadderStudios/MoonMind#4105: absent/empty/disabled vector fields pass."""
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()

    async def _identity_validate_skill_step_inputs(*, initial_parameters, **_kwargs):
        return SimpleNamespace(
            valid=True,
            parameters=initial_parameters,
            error_dicts=lambda: [],
        )

    monkeypatch.setattr(
        "api_service.api.routers.executions.validate_skill_step_inputs",
        _identity_validate_skill_step_inputs,
    )

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "rag": {},
                "followUpRetrieval": {"enabled": False},
                "workflow": {
                    "instructions": "Run without vector retrieval.",
                    "steps": [
                        {
                            "id": "step-1",
                            "title": "Step",
                            "type": "skill",
                            "skill": {
                                "id": "noop",
                                "inputs": {},
                                "inputContractDigest": "sha256:saved",
                            },
                        }
                    ],
                },
            },
        },
    )

    assert response.status_code == 201, response.text
    initial_parameters = service.create_execution.await_args.kwargs["initial_parameters"]
    assert "rag" not in initial_parameters
    assert "followUpRetrieval" not in initial_parameters


def test_create_task_shaped_execution_normalizes_skill_inputs(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MM-1058: new Skill authoring payloads emit inputs and preserve digests."""
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()

    async def _identity_validate_skill_step_inputs(*, initial_parameters, **_kwargs):
        return SimpleNamespace(
            valid=True,
            parameters=initial_parameters,
            error_dicts=lambda: [],
        )

    monkeypatch.setattr(
        "api_service.api.routers.executions.validate_skill_step_inputs",
        _identity_validate_skill_step_inputs,
    )

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "workflow": {
                    "instructions": "Run a skill step without args.",
                    "steps": [
                        {
                            "id": "skill-empty-args",
                            "title": "Skill with inputs",
                            "type": "skill",
                            "skill": {
                                "id": "noop",
                                "inputs": {},
                                "inputContractDigest": "sha256:saved",
                            },
                        }
                    ],
                },
            },
        },
    )

    assert response.status_code == 201, response.text
    create_kwargs = service.create_execution.await_args.kwargs
    initial_parameters = create_kwargs["initial_parameters"]
    normalized_steps = initial_parameters["workflow"]["steps"]
    assert len(normalized_steps) == 1
    assert normalized_steps[0]["skill"] == {
        "id": "noop",
        "inputs": {},
        "inputContractDigest": "sha256:saved",
    }


def test_create_task_shaped_execution_accepts_legacy_skill_args_as_inputs(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    """MM-1058: legacy Skill args remain accepted but normalize to inputs."""
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "workflow": {
                    "instructions": "Run a legacy skill step.",
                    "steps": [
                        {
                            "id": "skill-legacy-args",
                            "type": "skill",
                            "skill": {"id": "noop", "args": {"issueKey": "MM-1047"}},
                        }
                    ],
                },
            },
        },
    )

    assert response.status_code == 201, response.text
    initial_parameters = service.create_execution.await_args.kwargs[
        "initial_parameters"
    ]
    normalized_steps = initial_parameters["workflow"]["steps"]
    assert normalized_steps[0]["skill"] == {
        "id": "noop",
        "inputs": {"issueKey": "MM-1047"},
    }


def test_create_task_shaped_execution_records_skill_digest_mismatch_diagnostic(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MM-1058: digest mismatches produce backend diagnostics without values."""
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()

    async def _identity_validate_skill_step_inputs(*, initial_parameters, **_kwargs):
        return SimpleNamespace(
            valid=True,
            parameters=initial_parameters,
            error_dicts=lambda: [],
        )

    monkeypatch.setattr(
        "api_service.api.routers.executions.validate_skill_step_inputs",
        _identity_validate_skill_step_inputs,
    )

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "workflow": {
                    "instructions": "Run a stale draft skill step.",
                    "steps": [
                        {
                            "id": "skill-stale-digest",
                            "type": "skill",
                            "skill": {
                                "id": "noop",
                                "inputs": {"issueKey": "MM-1058"},
                                "inputContractDigest": "sha256:old",
                                "currentInputContractDigest": "sha256:new",
                            },
                        }
                    ],
                },
            },
        },
    )

    assert response.status_code == 201, response.text
    initial_parameters = service.create_execution.await_args.kwargs[
        "initial_parameters"
    ]
    normalized_step = initial_parameters["workflow"]["steps"][0]
    assert normalized_step["skill"] == {
        "id": "noop",
        "inputs": {"issueKey": "MM-1058"},
        "inputContractDigest": "sha256:old",
        "currentInputContractDigest": "sha256:new",
    }
    assert normalized_step["diagnostics"][0] == {
        "code": "skill_input_contract_digest_mismatch",
        "severity": "warning",
        "path": "payload.workflow.steps[0].skill.inputContractDigest",
        "message": (
            "Skill input contract changed since this draft was saved; submitted "
            "values were preserved and revalidated against the current contract."
        ),
        "recoverable": True,
    }
    assert "MM-1058" not in str(normalized_step["diagnostics"])


def test_create_task_shaped_execution_rejects_attachments_when_policy_disabled(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    test_client, service, _user = client
    monkeypatch.setattr(settings.workflow, "agent_job_attachment_enabled", False)

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "workflow": {
                    "instructions": "Review the uploaded screenshot.",
                    "inputAttachments": [
                        {
                            "artifactId": "art_01IMAGEINPUT0000000000000",
                            "filename": "wireframe.png",
                            "contentType": "image/png",
                            "sizeBytes": 128,
                        }
                    ],
                },
            },
        },
    )

    assert response.status_code == 422
    assert "attachment policy is disabled" in response.json()["detail"]["message"]
    service.create_execution.assert_not_awaited()

def test_create_task_shaped_execution_rejects_unknown_attachment_fields(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    test_client, service, _user = client
    monkeypatch.setattr(settings.workflow, "agent_job_attachment_enabled", True)

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "workflow": {
                    "instructions": "Review the uploaded screenshot.",
                    "inputAttachments": [
                        {
                            "artifactId": "art_01IMAGEINPUT0000000000000",
                            "filename": "wireframe.png",
                            "contentType": "image/png",
                            "sizeBytes": 128,
                            "caption": "unsupported future field",
                        }
                    ],
                },
            },
        },
    )

    assert response.status_code == 422
    assert "unsupported fields" in response.json()["detail"]["message"]
    service.create_execution.assert_not_awaited()

def test_create_task_shaped_execution_rejects_unsupported_runtime_with_attachments(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    test_client, service, _user = client
    monkeypatch.setattr(settings.workflow, "agent_job_attachment_enabled", True)
    execute = AsyncMock(
        return_value=_ExecuteResult(
            [
                SimpleNamespace(
                    artifact_id="art_01IMAGEINPUT0000000000000",
                    status=TemporalArtifactStatus.COMPLETE,
                    content_type="image/png",
                    size_bytes=128,
                )
            ]
        )
    )
    test_client.app.dependency_overrides[get_async_session] = lambda: SimpleNamespace(
        execute=execute
    )

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "targetRuntime": "unsupported_runtime",
                "workflow": {
                    "instructions": "Review the uploaded screenshot.",
                    "inputAttachments": [
                        {
                            "artifactId": "art_01IMAGEINPUT0000000000000",
                            "filename": "wireframe.png",
                            "contentType": "image/png",
                            "sizeBytes": 128,
                        }
                    ],
                },
            },
        },
    )

    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["code"] == "invalid_execution_request"
    assert "payload.targetRuntime" in detail["message"]
    assert "must be one of" in detail["message"]
    execute.assert_not_awaited()
    service.create_execution.assert_not_awaited()


def test_create_task_shaped_execution_rejects_missing_default_provider_profile(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()
    db_session = SimpleNamespace(
        get=AsyncMock(return_value=None),
        commit=AsyncMock(),
    )
    test_client.app.dependency_overrides[get_async_session] = lambda: db_session
    snapshot = {
        "profileId": "default",
        "version": 1,
        "digest": "sha256:" + "1" * 64,
        "providerProfileRef": "codex-oauth-profile",
        "executionProfileRef": "on-demand-docker",
        "launchPolicyRef": "codex-on-demand@1",
        "agentId": "codex-native-ui",
        "document": {"model": {}, "rag": {}, "capture": {}, "workspace": {}},
    }

    with patch(
        "api_service.api.routers.executions.resolve_default_agent_profile_snapshot",
        new=AsyncMock(return_value=snapshot),
    ) as resolve_default_profile:
        response = test_client.post(
            "/api/executions",
            json={
                "type": "workflow",
                "payload": {
                    "targetRuntime": "omnigent",
                    "omnigent": {
                        "executionTargetRef": "on-demand-docker",
                        "launchPolicyRef": "codex-on-demand@1",
                    },
                    "workflow": {
                        "instructions": "Run through Omnigent.",
                        "runtime": {
                            "mode": "omnigent",
                            "executionProfileRef": "codex-oauth-profile",
                        },
                    },
                },
            },
        )

    assert response.status_code == 422, response.text
    assert response.json()["detail"] == {
        "code": "invalid_execution_request",
        "message": "Provider profile not found: 'codex-oauth-profile'.",
    }
    db_session.get.assert_awaited_once_with(
        ManagedAgentProviderProfile, "codex-oauth-profile"
    )
    resolve_default_profile.assert_not_awaited()
    db_session.commit.assert_not_awaited()
    service.create_execution.assert_not_awaited()


@pytest.mark.parametrize("explicit_configuration", [False, True])
@pytest.mark.parametrize("step_capture", [None, {"snapshots": False}])
def test_create_execution_resolves_authored_capture_with_the_profile(
    step_capture,
    explicit_configuration,
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client
    provider = SimpleNamespace(
        profile_id="codex-openai-oauth", provider_id="openai", runtime_id="codex_cli"
    )
    test_client.app.dependency_overrides[get_async_session] = lambda: SimpleNamespace(
        get=AsyncMock(return_value=provider), commit=AsyncMock(), refresh=AsyncMock()
    )
    resolver = AsyncMock(side_effect=HTTPException(409, "reached the resolver"))
    name = "resolve_agent_profile_snapshot"
    if not explicit_configuration:
        name = "resolve_default_agent_profile_snapshot"
    step = {"id": "one", "instructions": "Run.", "runtime": {"mode": "omnigent"}}
    if step_capture:
        step["runtime"]["omnigent"] = {"capture": step_capture}
    payload = {
        "targetRuntime": "omnigent",
        "omnigent": {"capture": {"retentionDays": 5}},
        "workflow": {
            "instructions": "Run through Omnigent.",
            "runtime": {"mode": "omnigent", "profileId": "codex-openai-oauth"},
            "steps": [step],
        },
    }
    if explicit_configuration:
        payload["agentProfile"] = {
            "profileId": "team-codex",
            "providerProfileRef": "codex-openai-oauth",
        }
    with patch(f"api_service.api.routers.executions.{name}", new=resolver):
        response = test_client.post(
            "/api/executions", json={"type": "workflow", "payload": payload}
        )

    if step_capture:
        assert response.status_code == 422, response.text
        assert "steps[0].runtime.omnigent.capture" in response.text
        resolver.assert_not_awaited()
    else:
        assert response.status_code == 409, response.text
        assert resolver.await_args.kwargs["authored_capture"] == {"retentionDays": 5}
    service.create_execution.assert_not_awaited()


@pytest.mark.parametrize("root_capabilities", [None, [], ["git", "gh"]])
@pytest.mark.parametrize("capability_location", ["steps", "tool", "skill"])
def test_create_execution_keeps_resolved_agent_profile_out_of_authored_omnigent(
    root_capabilities,
    capability_location,
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()
    provider_profile = SimpleNamespace(
        profile_id="codex-openai-oauth", provider_id="openai"
    )
    db_session = SimpleNamespace(
        get=AsyncMock(side_effect=[provider_profile, None]),
        commit=AsyncMock(),
        refresh=AsyncMock(),
    )
    test_client.app.dependency_overrides[get_async_session] = lambda: db_session
    snapshot = {
        "schemaVersion": "moonmind.omnigent-agent-profile-snapshot.v1",
        "profileId": "omnigent-bootstrap-default",
        "version": 1,
        "digest": "sha256:" + "a" * 64,
        "providerProfileRef": "codex-openai-oauth",
        "executionProfileRef": "omnigent-codex@1",
        "launchPolicyRef": "codex-on-demand@1",
        "agentId": "upstream-codex-agent",
        "document": {
            "model": {"settings": {}},
            "rag": {},
            "capture": {"stream": True},
            "workspace": {"mutation": "allowed"},
        },
    }

    profile_resolver = AsyncMock(return_value=snapshot)
    plan_binding = OmnigentExecutionPlanBinding(
        planRef="omnigent-execution-plan:sha256:" + "b" * 64,
        planDigest="sha256:" + "b" * 64,
        planArtifactRef="art_plan_1",
        taskInputSnapshotRef="art_task_1",
        taskInputSnapshotDigest="sha256:" + "c" * 64,
    )
    # MoonLadderStudios/MoonMind#3833: the compiled plan carries the frozen
    # runtime-provider rollout decision, and the submission records it beside
    # the plan binding so Workflow Detail shows the truthful selected path.
    from moonmind.omnigent.harness_platform.execution_plan import (
        RuntimeProviderRolloutRecord,
    )

    rollout_record = RuntimeProviderRolloutRecord.model_validate(
        {
            "policyVersion": "moonmind.omnigent-runtime-provider-rollout/v1",
            "policyGeneration": 1,
            "combinationKey": (
                "omnigent-runtime-provider-combination:sha256:" + "d" * 64
            ),
            "targetId": "codex.generic-omnigent",
            "pathClass": "generic_omnigent",
            "state": "new_work_default",
            "ruleGeneration": 1,
            "reasonCode": "rollout_new_work_default",
        }
    )
    compiled_plan = _compiled_plan_result(
        binding=plan_binding,
        artifact_refs=("art_profile_1", "art_skills_1", "art_plan_1"),
        resolved_skillset_ref="art_skills_1",
        runtime_provider_rollout=rollout_record.model_dump(mode="json", by_alias=True),
    )
    capability_contract = (
        {
            "steps": [
                {
                    "id": "implement",
                    "skill": {"id": "auto", "requiredCapabilities": ["git"]},
                },
                {
                    "id": "publish",
                    "skill": {"id": "auto", "requiredCapabilities": ["git", "gh"]},
                },
            ]
        }
        if capability_location == "steps"
        else {
            capability_location: {"name": "auto", "requiredCapabilities": ["git", "gh"]}
        }
    )
    with (
        patch(
            "api_service.api.routers.executions.resolve_agent_profile_snapshot",
            new=profile_resolver,
        ),
        patch(
            "api_service.services.omnigent_execution_plan_service.persist_json_artifact",
            new=AsyncMock(return_value=("art_task_1", "sha256:" + "c" * 64)),
        ),
        patch(
            "api_service.services.omnigent_execution_plan_service.compile_and_persist_execution_plan",
            new=AsyncMock(return_value=compiled_plan),
        ),
        patch(
            "api_service.api.routers.executions.get_temporal_artifact_service",
            return_value=SimpleNamespace(),
        ),
    ):
        response = test_client.post(
            "/api/executions",
            json={
                "type": "workflow",
                "payload": {
                    "targetRuntime": "omnigent",
                    "requiredCapabilities": root_capabilities,
                    "agentProfile": {
                        "profileId": "omnigent-bootstrap-default",
                        "providerProfileRef": "codex-openai-oauth",
                    },
                    "omnigent": {
                        "executionTargetRef": "omnigent-codex@1",
                        "launchPolicyRef": "codex-on-demand@1",
                    },
                    "workflow": {
                        "instructions": "Run the selected agent profile.",
                        **capability_contract,
                        "runtime": {"mode": "omnigent"},
                    },
                },
            },
        )

    assert response.status_code == 201, response.text
    assert profile_resolver.await_args.kwargs["selection"] == {
        "profileId": "omnigent-bootstrap-default",
        "providerProfileRef": "codex-openai-oauth",
        "launchPolicyRef": "codex-on-demand@1",
    }
    initial_parameters = service.create_execution.await_args.kwargs[
        "initial_parameters"
    ]
    assert initial_parameters["agentProfileSnapshot"] == snapshot
    assert initial_parameters["requiredCapabilities"] == ["git", "gh"]
    assert initial_parameters["profileId"] == "codex-openai-oauth"
    assert initial_parameters["omnigentExecutionPlan"] == plan_binding.model_dump(
        mode="json", by_alias=True, exclude_none=True
    )
    # The rollout decision is a sibling key, never a new field inside the
    # compatibility-sensitive plan binding.
    assert "runtimeProviderTarget" not in initial_parameters["omnigentExecutionPlan"]
    assert initial_parameters["runtimeProviderTarget"] == {
        "policyVersion": "moonmind.omnigent-runtime-provider-rollout/v1",
        "policyGeneration": 1,
        "combinationKey": ("omnigent-runtime-provider-combination:sha256:" + "d" * 64),
        "targetId": "codex.generic-omnigent",
        "pathClass": "generic_omnigent",
        "state": "new_work_default",
        "ruleGeneration": 1,
        "reasonCode": "rollout_new_work_default",
    }
    assert initial_parameters["omnigent"] == {
        "executionTargetRef": "omnigent-codex@1",
        "launchPolicyRef": "codex-on-demand@1",
    }
    assert "agentProfileRef" not in initial_parameters["omnigent"]
    assert "executionProfileRef" not in initial_parameters["omnigent"]
    assert "agent" not in initial_parameters["omnigent"]


@pytest.mark.parametrize(
    "refusal,status_code",
    [
        ("ProcessHomeUnverified", 503),
        ("ProcessHomeUnsupported", 422),
        ("ProcessHomeDenied", 422),
    ],
)
def test_create_execution_answers_each_process_home_refusal_with_its_cause(
    refusal,
    status_code,
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    """Only an unverified HOME check is retryable; nothing starts for any refusal."""

    from moonmind.omnigent.harness_platform import materializers

    test_client, service, _user = client
    db_session = SimpleNamespace(
        get=AsyncMock(
            side_effect=[
                SimpleNamespace(profile_id="claude-oauth", provider_id="anthropic"),
                None,
            ]
        ),
        commit=AsyncMock(),
        refresh=AsyncMock(),
    )
    test_client.app.dependency_overrides[get_async_session] = lambda: db_session
    snapshot = {
        "schemaVersion": "moonmind.omnigent-agent-profile-snapshot.v1",
        "profileId": "omnigent-bootstrap-default",
        "version": 1,
        "digest": "sha256:" + "a" * 64,
        "providerProfileRef": "claude-oauth",
        "executionProfileRef": "omnigent-claude@1",
        "launchPolicyRef": "claude-on-demand@1",
        "agentId": "upstream-claude-agent",
        "document": {"model": {"settings": {}}, "rag": {}, "capture": {"stream": True}},
    }
    error = getattr(materializers, refusal)(f"{refusal}: cause and guidance")
    with (
        patch(
            "api_service.api.routers.executions.resolve_agent_profile_snapshot",
            new=AsyncMock(return_value=snapshot),
        ),
        patch(
            "api_service.services.omnigent_execution_plan_service.persist_json_artifact",
            new=AsyncMock(return_value=("art_task_1", "sha256:" + "c" * 64)),
        ),
        patch(
            "api_service.services.omnigent_execution_plan_service.compile_and_persist_execution_plan",
            new=AsyncMock(side_effect=error),
        ),
        patch(
            "api_service.api.routers.executions.get_temporal_artifact_service",
            return_value=SimpleNamespace(),
        ),
    ):
        response = test_client.post(
            "/api/executions",
            json={
                "type": "workflow",
                "payload": {
                    "targetRuntime": "omnigent",
                    "agentProfile": {
                        "profileId": "omnigent-bootstrap-default",
                        "providerProfileRef": "claude-oauth",
                    },
                    "workflow": {
                        "instructions": "Run the selected agent profile.",
                        "runtime": {"mode": "omnigent"},
                    },
                },
            },
        )

    assert response.status_code == status_code, response.text
    assert response.json()["detail"] == {
        "code": error.code,
        "message": f"{refusal}: cause and guidance",
    }
    service.create_execution.assert_not_awaited()


def test_api_execution_compiles_opencode_plan_before_temporal_schedule(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    from moonmind.workflows.temporal.artifacts import ArtifactTransactionOwnership
    from moonmind.omnigent.harness_platform.stores import SessionExecutionPlanStore

    test_client, temporal_service, _user = client
    events: list[str] = []
    compiled_parameters: dict[str, object] = {}

    async def create_execution(**_kwargs):
        events.append("temporal_schedule")
        return _build_execution_record()

    temporal_service.create_execution.side_effect = create_execution
    provider_profile = SimpleNamespace(
        profile_id="opencode-go-default", provider_id="opencode-go"
    )
    db_session = SimpleNamespace(
        get=AsyncMock(side_effect=[provider_profile, None]),
        commit=AsyncMock(),
        refresh=AsyncMock(),
    )
    test_client.app.dependency_overrides[get_async_session] = lambda: db_session
    snapshot = {
        "schemaVersion": "moonmind.omnigent-agent-profile-snapshot.v1",
        "profileId": "opencode-default",
        "version": 1,
        "digest": "sha256:" + "a" * 64,
        "providerProfileRef": "opencode-go-default",
        "executionProfileRef": "omnigent-opencode@1",
        "allowedLaunchPolicyRefs": ["opencode-on-demand@1"],
        "launchPolicyRef": "opencode-on-demand@1",
        "agentId": "opencode-agent",
        "policyRef": "omnigent-policy:sha256:" + "d" * 64,
        "document": {
            "model": {"model": "opencode/model", "settings": {}},
            "rag": {},
            "capture": {"stream": True},
            "workspace": {"mutation": "allowed"},
            "harness": "opencode-native",
        },
    }
    plan_binding = OmnigentExecutionPlanBinding(
        planRef="omnigent-execution-plan:sha256:" + "b" * 64,
        planDigest="sha256:" + "b" * 64,
        planArtifactRef="art_opencode_plan",
        taskInputSnapshotRef="art_opencode_task",
        taskInputSnapshotDigest="sha256:" + "c" * 64,
    )

    async def persist_snapshot(**_kwargs):
        events.append("task_snapshot")
        return "art_opencode_task", "sha256:" + "c" * 64

    async def compile_plan(**_kwargs):
        events.append("execution_plan")
        compiled_parameters.update(_kwargs["initial_parameters"])
        assert _kwargs["db_session"] is db_session
        assert isinstance(_kwargs["execution_plan_store"], SessionExecutionPlanStore)
        assert _kwargs["execution_plan_store"]._session is db_session
        return _compiled_plan_result(
            binding=plan_binding,
            artifact_refs=("art_profile", "art_skills", "art_opencode_plan"),
            resolved_skillset_ref="art_skills",
        )

    with (
        patch(
            "api_service.api.routers.executions.resolve_agent_profile_snapshot",
            new=AsyncMock(return_value=snapshot),
        ),
        patch(
            "api_service.services.omnigent_execution_plan_service.persist_json_artifact",
            new=persist_snapshot,
        ),
        patch(
            "api_service.services.omnigent_execution_plan_service.compile_and_persist_execution_plan",
            new=compile_plan,
        ),
        patch(
            "api_service.api.routers.executions.get_temporal_artifact_service",
            return_value=SimpleNamespace(),
        ) as artifact_factory,
    ):
        response = test_client.post(
            "/api/executions",
            json={
                "type": "workflow",
                "payload": {
                    "targetRuntime": "omnigent",
                    "agentProfile": {
                        "profileId": "opencode-default",
                        "providerProfileRef": "opencode-go-default",
                    },
                    "omnigent": {
                        "executionTargetRef": "omnigent-opencode@1",
                        "launchPolicyRef": "opencode-on-demand@1",
                    },
                    "workflow": {
                        "instructions": "Prove OpenCode through the product path.",
                        "runtime": {
                            "mode": "omnigent",
                            "model": "opencode-go/gpt-5.6-luna",
                            "effort": "xhigh",
                        },
                    },
                },
            },
        )

    assert response.status_code == 201, response.text
    artifact_factory.assert_called_once_with(
        db_session, transaction_ownership=ArtifactTransactionOwnership.CALLER
    )
    assert events == ["task_snapshot", "execution_plan", "temporal_schedule"]
    assert compiled_parameters["model"] == "opencode-go/gpt-5.6-luna"
    assert compiled_parameters["effort"] == "xhigh"
    assert compiled_parameters["modelSource"] == "task_override"
    initial_parameters = temporal_service.create_execution.await_args.kwargs[
        "initial_parameters"
    ]
    assert initial_parameters["model"] == "opencode-go/gpt-5.6-luna"
    assert initial_parameters["effort"] == "xhigh"
    assert initial_parameters["omnigentExecutionPlan"]["planRef"] == (
        plan_binding.plan_ref
    )


@pytest.mark.parametrize(
    (
        "provider_default_model",
        "provider_model_tiers",
        "provider_default_tier",
        "expected_model",
        "expected_model_source",
    ),
    [
        (
            "opencode/muse-spark-1.2-contributor-free",
            [
                {
                    "label": "Muse Spark 1.2 Contributor Free",
                    "model": "opencode/muse-spark-1.2-contributor-free",
                    "effort": "xhigh",
                    "parameters": {},
                    "annotations": {},
                }
            ],
            1,
            "opencode/muse-spark-1.2-contributor-free",
            "profile_default_tier",
        ),
        (
            None,
            [],
            None,
            "opencode-go/muse-spark-1.2-contributor",
            "none",
        ),
    ],
)
def test_api_execution_keeps_authoritative_model_in_opencode_plan(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
    provider_default_model: str | None,
    provider_model_tiers: list[dict[str, object]],
    provider_default_tier: int | None,
    expected_model: str,
    expected_model_source: str,
) -> None:
    """Replay Provider Profile and Agent Profile model authority handoffs."""

    test_client, temporal_service, _user = client
    temporal_service.create_execution.return_value = _build_execution_record()
    provider_profile = SimpleNamespace(
        profile_id="opencode-zen-free",
        runtime_id="opencode",
        provider_id="opencode",
        default_model=provider_default_model,
        default_effort="xhigh",
        model_tiers=provider_model_tiers,
        default_model_tier=provider_default_tier,
        enabled=True,
        auth_state="connected",
        disabled_reason=None,
    )
    db_session = SimpleNamespace(
        get=AsyncMock(
            side_effect=[provider_profile, provider_profile, None]
        ),
        commit=AsyncMock(),
        refresh=AsyncMock(),
    )
    test_client.app.dependency_overrides[get_async_session] = lambda: db_session
    snapshot = {
        "schemaVersion": "moonmind.omnigent-agent-profile-snapshot.v1",
        "profileId": "omnigent-opencode-default",
        "version": 11,
        "digest": "sha256:" + "a" * 64,
        "providerProfileRef": "opencode-zen-free",
        "executionProfileRef": "generic-omnigent-host@1",
        "allowedLaunchPolicyRefs": ["omnigent-on-demand@1"],
        "launchPolicyRef": "omnigent-on-demand@1",
        "agentId": "opencode-native-ui",
        "document": {
            # The Agent Profile remains authoritative unless Provider Profile
            # resolution establishes a more specific model source.
            "model": {
                "qualifiedId": "opencode-go/muse-spark-1.2-contributor",
                "effort": "xhigh",
                "settings": {},
            },
            "rag": {},
            "capture": {"stream": True},
            "workspace": {"mutation": "allowed"},
            "harness": {"id": "opencode-native"},
            "schemaVersion": "moonmind.omnigent-agent-profile.v2",
        },
    }
    plan_binding = OmnigentExecutionPlanBinding(
        planRef="omnigent-execution-plan:sha256:" + "b" * 64,
        planDigest="sha256:" + "b" * 64,
        planArtifactRef="art_zen_plan",
        taskInputSnapshotRef="art_zen_task",
        taskInputSnapshotDigest="sha256:" + "c" * 64,
    )
    compiled_parameters: dict[str, object] = {}

    async def compile_plan(**kwargs):
        compiled_parameters.update(kwargs["initial_parameters"])
        return _compiled_plan_result(
            binding=plan_binding,
            artifact_refs=("art_profile", "art_skills", "art_zen_plan"),
            resolved_skillset_ref="art_skills",
        )

    with (
        patch(
            "api_service.api.routers.executions.resolve_agent_profile_snapshot",
            new=AsyncMock(return_value=snapshot),
        ),
        patch(
            "api_service.services.omnigent_execution_plan_service.persist_json_artifact",
            new=AsyncMock(return_value=("art_zen_task", "sha256:" + "c" * 64)),
        ),
        patch(
            "api_service.services.omnigent_execution_plan_service.compile_and_persist_execution_plan",
            new=compile_plan,
        ),
        patch(
            "api_service.api.routers.executions.get_temporal_artifact_service",
            return_value=SimpleNamespace(),
        ),
    ):
        response = test_client.post(
            "/api/executions",
            json={
                "type": "workflow",
                "payload": {
                    "targetRuntime": "omnigent",
                    "agentProfile": {
                        "profileId": "omnigent-opencode-default",
                        "providerProfileRef": "opencode-zen-free",
                    },
                    "omnigent": {
                        "executionTargetRef": "omnigent-opencode-default@11",
                        "launchPolicyRef": "omnigent-on-demand@1",
                    },
                    "workflow": {
                        "instructions": "Run credentialless OpenCode.",
                        "runtime": {
                            "mode": "omnigent",
                            "profileId": "opencode-zen-free",
                        },
                    },
                },
            },
        )

    assert response.status_code == 201, response.text
    assert compiled_parameters["model"] == expected_model
    assert compiled_parameters["effort"] == "xhigh"
    assert compiled_parameters["modelSource"] == expected_model_source
    initial_parameters = temporal_service.create_execution.await_args.kwargs[
        "initial_parameters"
    ]
    assert initial_parameters["model"] == expected_model
    if provider_model_tiers:
        assert initial_parameters["modelTierResolution"]["resolvedModel"] == (
            expected_model
        )
    else:
        assert "modelTierResolution" not in initial_parameters


@pytest.mark.parametrize(
    "authored_runtime,expected_model,expected_source",
    [
        ({}, "gpt-7-sol", "profile_default_tier"),
        ({"modelTier": 2}, "gpt-7-sol", "requested_tier"),
        # An authored Custom pair stays the selected model.
        ({"model": "gpt-6.1-sol", "effort": "medium"}, "gpt-6.1-sol", "task_override"),
    ],
)
def test_api_new_admission_rerun_resolves_the_current_family_release(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
    authored_runtime: dict[str, object],
    expected_model: str,
    expected_source: str,
) -> None:
    """A rerun draft carries its source's resolution only as diagnostics."""

    from moonmind.provider_profiles.model_families import (
        first_party_family_tier_template,
    )

    test_client, temporal_service, _user = client
    temporal_service.create_execution.return_value = _build_execution_record()
    tiers, default_tier = first_party_family_tier_template("codex_cli", "openai")
    provider_profile = SimpleNamespace(
        profile_id="codex_openai_oauth",
        runtime_id="codex_cli",
        provider_id="openai",
        default_model=None,
        default_effort=None,
        model_tiers=tiers,
        default_model_tier=default_tier,
        enabled=True,
        auth_state="connected",
        disabled_reason=None,
        # Sol 7 was released after the source execution was admitted.
        model_catalog_evidence_json={
            "models": [{"id": "gpt-6.1-sol"}, {"id": "gpt-7-sol"}]
        },
    )
    db_session = SimpleNamespace(
        get=AsyncMock(side_effect=[provider_profile, provider_profile, None]),
        commit=AsyncMock(),
        refresh=AsyncMock(),
    )
    test_client.app.dependency_overrides[get_async_session] = lambda: db_session
    snapshot = {
        "schemaVersion": "moonmind.omnigent-agent-profile-snapshot.v1",
        "profileId": "omnigent-codex-default",
        "version": 4,
        "digest": "sha256:" + "a" * 64,
        "providerProfileRef": "codex_openai_oauth",
        "executionProfileRef": "omnigent-codex@1",
        "allowedLaunchPolicyRefs": ["codex-on-demand@1"],
        "launchPolicyRef": "codex-on-demand@1",
        "agentId": "codex-native-agent",
        "document": {
            "model": {"model": "example/model", "settings": {}},
            "capture": {"stream": True},
            "workspace": {"mutation": "allowed"},
            "harness": {"id": "codex-native"},
            "schemaVersion": "moonmind.omnigent-agent-profile.v2",
        },
    }
    source_resolution = {
        "requestedModelTier": authored_runtime.get("modelTier"),
        "effectiveModelTier": 2,
        "resolvedModel": "gpt-6.1-sol",
        "resolvedEffort": "medium",
        "modelSource": "profile_default_tier",
        "effortSource": "profile_default_tier",
        "modelFamily": "sol",
        "modelMode": "automatic",
        "familyResolutionStatus": "resolved",
        "familyResolutionSource": "catalog",
        "providerProfileId": "codex_openai_oauth",
    }
    plan_binding = OmnigentExecutionPlanBinding(
        planRef="omnigent-execution-plan:sha256:" + "b" * 64,
        planDigest="sha256:" + "b" * 64,
        planArtifactRef="art_rerun_plan",
        taskInputSnapshotRef="art_rerun_task",
        taskInputSnapshotDigest="sha256:" + "c" * 64,
    )
    compiled_parameters: dict[str, object] = {}

    async def compile_plan(**kwargs):
        compiled_parameters.update(kwargs["initial_parameters"])
        return _compiled_plan_result(
            binding=plan_binding,
            artifact_refs=("art_profile", "art_skills", "art_rerun_plan"),
            resolved_skillset_ref="art_skills",
        )

    with (
        patch(
            "api_service.api.routers.executions.resolve_agent_profile_snapshot",
            new=AsyncMock(return_value=snapshot),
        ),
        patch(
            "api_service.services.omnigent_execution_plan_service.persist_json_artifact",
            new=AsyncMock(return_value=("art_rerun_task", "sha256:" + "c" * 64)),
        ),
        patch(
            "api_service.services.omnigent_execution_plan_service.compile_and_persist_execution_plan",
            new=compile_plan,
        ),
        patch(
            "api_service.api.routers.executions.get_temporal_artifact_service",
            return_value=SimpleNamespace(),
        ),
    ):
        response = test_client.post(
            "/api/executions",
            json={
                "type": "workflow",
                "payload": {
                    "targetRuntime": "omnigent",
                    "agentProfile": {
                        "profileId": "omnigent-codex-default",
                        "providerProfileRef": "codex_openai_oauth",
                    },
                    "omnigent": {
                        "executionTargetRef": "omnigent-codex-default@4",
                        "launchPolicyRef": "codex-on-demand@1",
                    },
                    "workflow": {
                        "instructions": "Rerun the nightly report.",
                        # The source's authored selection plus the resolution
                        # it recorded when it was admitted.
                        "runtime": {
                            "mode": "omnigent",
                            "profileId": "codex_openai_oauth",
                            **authored_runtime,
                            "resolvedModel": "gpt-6.1-sol",
                            "resolvedEffort": "medium",
                            "modelTierResolution": source_resolution,
                        },
                    },
                },
            },
        )

    assert response.status_code == 201, response.text
    assert compiled_parameters["model"] == expected_model
    assert compiled_parameters["effort"] == "medium"
    assert compiled_parameters["modelSource"] == expected_source
    initial_parameters = temporal_service.create_execution.await_args.kwargs[
        "initial_parameters"
    ]
    assert initial_parameters["model"] == expected_model
    assert initial_parameters["modelSource"] == expected_source
    # The new admission records its own resolution, not the source's.
    resolution = initial_parameters["modelTierResolution"]
    assert resolution["resolvedModel"] == expected_model
    assert resolution["modelSource"] == expected_source
    if expected_source != "task_override":
        assert resolution["modelMode"] == "automatic"
        assert resolution["familyResolutionSource"] != "admitted_selection"


def test_api_idempotent_omnigent_retry_reuses_recorded_plan_before_resolution(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, temporal_service, _user = client
    existing = _build_execution_record()
    existing.parameters = {
        "targetRuntime": "omnigent",
        "workflow": {"instructions": "Use the first admitted plan."},
        "omnigentExecutionPlan": {
            "planRef": "omnigent-execution-plan:sha256:" + "d" * 64,
            "planDigest": "sha256:" + "d" * 64,
            "planArtifactRef": "art_existing_plan",
            "taskInputSnapshotRef": "art_existing_task",
            "taskInputSnapshotDigest": "sha256:" + "e" * 64,
        },
    }
    existing.memo.update(
        {
            "omnigent_execution_plan_ref": existing.parameters[
                "omnigentExecutionPlan"
            ]["planRef"],
            "omnigent_execution_plan_digest": existing.parameters[
                "omnigentExecutionPlan"
            ]["planDigest"],
            "omnigent_execution_plan_artifact_ref": "art_existing_plan",
        }
    )
    db_session = SimpleNamespace(get=AsyncMock(return_value=existing))
    test_client.app.dependency_overrides[get_async_session] = lambda: db_session
    temporal_service.ensure_create_started.return_value = existing
    profile_resolver = AsyncMock()

    with patch(
        "api_service.api.routers.executions.resolve_agent_profile_snapshot",
        new=profile_resolver,
    ):
        response = test_client.post(
            "/api/executions",
            json={
                "type": "workflow",
                "payload": {
                    "idempotencyKey": "opencode-retry-1",
                    "targetRuntime": "omnigent",
                    "agentProfile": {
                        "profileId": "opencode-default",
                        "providerProfileRef": "opencode-go-default",
                    },
                    "workflow": {
                        "instructions": "Use the first admitted plan.",
                        "runtime": {"mode": "omnigent"},
                    },
                },
            },
        )

    assert response.status_code == 201, response.text
    assert response.json()["omnigentExecutionPlan"]["planRef"] == (
        existing.parameters["omnigentExecutionPlan"]["planRef"]
    )
    profile_resolver.assert_not_awaited()
    temporal_service.create_execution.assert_not_awaited()
    temporal_service.ensure_create_started.assert_awaited_once_with(existing)


def test_admitted_omnigent_execution_rejects_edited_rerun_reinterpretation(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    test_client, temporal_service, user = client
    monkeypatch.setattr(settings.temporal_dashboard, "actions_enabled", True)
    record = _build_execution_record(owner_id=str(user.id))
    record.parameters = {
        "targetRuntime": "omnigent",
        "workflow": {"instructions": "Use the admitted authority."},
        "omnigentExecutionPlan": {
            "planRef": "omnigent-execution-plan:sha256:" + "d" * 64,
            "planDigest": "sha256:" + "d" * 64,
            "planArtifactRef": "art-existing-plan",
            "taskInputSnapshotRef": "art-existing-task",
            "taskInputSnapshotDigest": "sha256:" + "e" * 64,
        },
    }
    temporal_service.describe_execution.return_value = record

    response = test_client.post(
        "/api/executions/mm:wf-1/update",
        json={
            "updateName": "RequestRerun",
            "parametersPatch": {
                "workflow": {"instructions": "Reinterpret current defaults."}
            },
        },
    )

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == (
        "omnigent_execution_plan_replacement_required"
    )
    temporal_service.update_execution.assert_not_awaited()


def test_create_execution_rejects_agent_profile_execution_target_mismatch(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client
    test_client.app.dependency_overrides[get_async_session] = _empty_session_override
    snapshot = {
        "schemaVersion": "moonmind.omnigent-agent-profile-snapshot.v1",
        "profileId": "omnigent-bootstrap-default",
        "version": 1,
        "digest": "sha256:" + "a" * 64,
        "providerProfileRef": "codex-openai-oauth",
        "executionProfileRef": "omnigent-codex@1",
        "launchPolicyRef": "codex-on-demand@1",
        "agentId": "upstream-codex-agent",
        "document": {
            "model": {"settings": {}},
            "rag": {},
            "capture": {"stream": True},
            "workspace": {"mutation": "allowed"},
        },
    }

    with patch(
        "api_service.api.routers.executions.resolve_agent_profile_snapshot",
        new=AsyncMock(return_value=snapshot),
    ):
        response = test_client.post(
            "/api/executions",
            json={
                "type": "workflow",
                "payload": {
                    "targetRuntime": "omnigent",
                    "agentProfile": {
                        "profileId": "omnigent-bootstrap-default",
                        "providerProfileRef": "codex-openai-oauth",
                    },
                    "omnigent": {
                        "executionTargetRef": "tampered-execution-profile",
                        "launchPolicyRef": "codex-on-demand@1",
                    },
                    "workflow": {
                        "instructions": "Run the selected agent profile.",
                        "runtime": {"mode": "omnigent"},
                    },
                },
            },
        )

    assert response.status_code == 422
    assert response.json()["detail"]["message"] == (
        "omnigent.executionTargetRef must match the selected Agent Profile "
        "executionProfileRef."
    )
    service.create_execution.assert_not_awaited()


def test_create_execution_accepts_generic_v2_profile_identity_as_target_ref(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    """Generic v2 targets advertise ``profileId@version``, not the realizer."""

    test_client, temporal_service, _user = client

    async def create_execution(**_kwargs):
        return _build_execution_record()

    temporal_service.create_execution.side_effect = create_execution
    provider_profile = SimpleNamespace(
        profile_id="opencode-go-default", provider_id="opencode-go"
    )
    db_session = SimpleNamespace(
        get=AsyncMock(side_effect=[provider_profile, None]),
        commit=AsyncMock(),
        refresh=AsyncMock(),
    )
    test_client.app.dependency_overrides[get_async_session] = lambda: db_session
    snapshot = {
        "schemaVersion": "moonmind.omnigent-agent-profile-snapshot.v1",
        "profileId": "omnigent-opencode-default",
        "version": 2,
        "digest": "sha256:" + "a" * 64,
        "providerProfileRef": "opencode-go-default",
        # The compiled plan carries the host realizer ref, which is distinct
        # from the readiness target identity the UI authors.
        "executionProfileRef": "generic-omnigent-host@1",
        "allowedLaunchPolicyRefs": ["omnigent-on-demand@1"],
        "launchPolicyRef": "omnigent-on-demand@1",
        "agentId": "opencode-native-ui",
        "policyRef": "omnigent-on-demand@1",
        "document": {
            "model": {"settings": {}},
            "rag": {},
            "capture": {"stream": True},
            "workspace": {"mutation": "allowed"},
        },
    }
    plan_binding = OmnigentExecutionPlanBinding(
        planRef="omnigent-execution-plan:sha256:" + "b" * 64,
        planDigest="sha256:" + "b" * 64,
        planArtifactRef="art_plan",
        taskInputSnapshotRef="art_task",
        taskInputSnapshotDigest="sha256:" + "c" * 64,
    )

    with (
        patch(
            "api_service.api.routers.executions.resolve_agent_profile_snapshot",
            new=AsyncMock(return_value=snapshot),
        ),
        patch(
            "api_service.services.omnigent_execution_plan_service.persist_json_artifact",
            new=AsyncMock(return_value=("art_task", "sha256:" + "c" * 64)),
        ),
        patch(
            "api_service.services.omnigent_execution_plan_service.compile_and_persist_execution_plan",
            new=AsyncMock(
                return_value=_compiled_plan_result(
                    binding=plan_binding,
                    artifact_refs=("art_profile", "art_skills", "art_plan"),
                    resolved_skillset_ref="art_skills",
                )
            ),
        ),
        patch(
            "api_service.api.routers.executions.get_temporal_artifact_service",
            return_value=SimpleNamespace(),
        ),
    ):
        response = test_client.post(
            "/api/executions",
            json={
                "type": "workflow",
                "payload": {
                    "targetRuntime": "omnigent",
                    "agentProfile": {
                        "profileId": "omnigent-opencode-default",
                        "version": 2,
                        "digest": "sha256:" + "a" * 64,
                        "providerProfileRef": "opencode-go-default",
                        "launchPolicyRef": "omnigent-on-demand@1",
                    },
                    "omnigent": {
                        "executionTargetRef": (
                            "omnigent-opencode-default@2"
                        ),
                        "launchPolicyRef": "omnigent-on-demand@1",
                    },
                    "workflow": {
                        "instructions": "Run the selected agent profile.",
                        "runtime": {"mode": "omnigent"},
                    },
                },
            },
        )

    assert response.status_code == 201, response.text
    temporal_service.create_execution.assert_awaited_once()


def test_create_task_shaped_execution_rejects_unsupported_step_runtime(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "targetRuntime": "codex_cli",
                "workflow": {
                    "instructions": "Validate step runtime early.",
                    "steps": [
                        {
                            "id": "bad-runtime",
                            "instructions": "This should fail before launch.",
                            "runtime": {"mode": "gemni_cli"},
                        }
                    ],
                },
            },
        },
    )

    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["code"] == "invalid_execution_request"
    assert (
        "payload.workflow.steps[0].runtime.mode must be one of:"
        in detail["message"]
    )
    service.create_execution.assert_not_awaited()


def test_create_task_shaped_execution_fetches_unique_attachments_in_one_query(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    test_client, service, _user = client
    monkeypatch.setattr(settings.workflow, "agent_job_attachment_enabled", True)
    service.create_execution.return_value = _build_execution_record()
    db_session = _artifact_session(
        [
            SimpleNamespace(
                artifact_id="art_01IMAGEINPUT0000000000001",
                status=TemporalArtifactStatus.COMPLETE,
                content_type="image/png",
                size_bytes=128,
            ),
            SimpleNamespace(
                artifact_id="art_01IMAGEINPUT0000000000002",
                status=TemporalArtifactStatus.COMPLETE,
                content_type="image/webp",
                size_bytes=256,
            ),
        ]
    )
    test_client.app.dependency_overrides[get_async_session] = lambda: db_session

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "workflow": {
                    "instructions": "Review uploaded screenshots.",
                    "inputAttachments": [
                        {
                            "artifactId": "art_01IMAGEINPUT0000000000001",
                            "filename": "one.png",
                            "contentType": "image/png",
                            "sizeBytes": 128,
                        },
                        {
                            "artifactId": "art_01IMAGEINPUT0000000000002",
                            "filename": "two.webp",
                            "contentType": "image/webp",
                            "sizeBytes": 256,
                        },
                    ],
                },
            },
        },
    )

    assert response.status_code == 201, response.json()
    attachment_queries = [
        call
        for call in db_session.execute.await_args_list
        if call.args[0].column_descriptions[0].get("entity") is TemporalArtifact
    ]
    assert len(attachment_queries) == 1
    service.create_execution.assert_awaited_once()


@pytest.mark.parametrize("configured", ["declared default", "unset"])
def test_default_attachment_policy_admits_text_and_markdown_documents(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
    monkeypatch: pytest.MonkeyPatch,
    configured: str,
) -> None:
    """Policy-document Skills read attachments without operator configuration."""
    test_client, service, _user = client
    monkeypatch.setattr(settings.workflow, "agent_job_attachment_enabled", True)
    field = type(settings.workflow).model_fields[
        "agent_job_attachment_allowed_content_types"
    ]
    monkeypatch.setattr(
        settings.workflow,
        "agent_job_attachment_allowed_content_types",
        field.default if configured == "declared default" else (),
    )
    service.create_execution.return_value = _build_execution_record()
    db_session = _artifact_session(
        [
            SimpleNamespace(
                artifact_id="art_01POLICYDOCUMENT000000001",
                status=TemporalArtifactStatus.COMPLETE,
                content_type="text/markdown",
                size_bytes=128,
            ),
            SimpleNamespace(
                artifact_id="art_01POLICYDOCUMENT000000002",
                status=TemporalArtifactStatus.COMPLETE,
                content_type="text/plain",
                size_bytes=64,
            ),
        ]
    )
    test_client.app.dependency_overrides[get_async_session] = lambda: db_session

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "workflow": {
                    "instructions": "Draft a framework pack from the policy.",
                    "inputAttachments": [
                        {
                            "artifactId": "art_01POLICYDOCUMENT000000001",
                            "filename": "security-policy.md",
                            "contentType": "text/markdown",
                            "sizeBytes": 128,
                        },
                        {
                            "artifactId": "art_01POLICYDOCUMENT000000002",
                            "filename": "access-standard.txt",
                            "contentType": "text/plain",
                            "sizeBytes": 64,
                        },
                    ],
                },
            },
        },
    )

    assert response.status_code == 201, response.json()
    service.create_execution.assert_awaited_once()


def test_create_task_shaped_execution_rejects_svg_attachment_type(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    test_client, service, _user = client
    monkeypatch.setattr(settings.workflow, "agent_job_attachment_enabled", True)
    monkeypatch.setattr(
        settings.workflow,
        "agent_job_attachment_allowed_content_types",
        ("image/png", "image/jpeg", "image/webp", "image/svg+xml"),
    )

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "workflow": {
                    "instructions": "Review the uploaded screenshot.",
                    "inputAttachments": [
                        {
                            "artifactId": "art_01IMAGEINPUT0000000000000",
                            "filename": "wireframe.svg",
                            "contentType": "image/svg+xml",
                            "sizeBytes": 128,
                        }
                    ],
                },
            },
        },
    )

    assert response.status_code == 422
    assert "image/svg+xml is not supported" in response.json()["detail"]["message"]
    service.create_execution.assert_not_awaited()

def test_create_task_shaped_execution_rejects_attachment_policy_limits(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    test_client, service, _user = client
    monkeypatch.setattr(settings.workflow, "agent_job_attachment_enabled", True)
    monkeypatch.setattr(settings.workflow, "agent_job_attachment_max_count", 1)

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "workflow": {
                    "instructions": "Review uploaded screenshots.",
                    "inputAttachments": [
                        {
                            "artifactId": "art_01IMAGEINPUT0000000000001",
                            "filename": "one.png",
                            "contentType": "image/png",
                            "sizeBytes": 128,
                        },
                        {
                            "artifactId": "art_01IMAGEINPUT0000000000002",
                            "filename": "two.png",
                            "contentType": "image/png",
                            "sizeBytes": 128,
                        },
                    ],
                },
            },
        },
    )

    assert response.status_code == 422
    assert "too many input attachments" in response.json()["detail"]["message"]
    service.create_execution.assert_not_awaited()

def test_create_task_shaped_execution_dedupes_and_normalizes_dependencies(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "workflow": {
                    "instructions": "Ship the Temporal integration.",
                    "dependsOn": ["dep-1", " dep-2 ", "", "dep-1", "dep-3"]
                },
            },
        },
    )

    assert response.status_code == 201, response.json()
    service.create_execution.assert_awaited_once()
    kwargs = service.create_execution.call_args.kwargs
    assert kwargs["initial_parameters"]["workflow"]["dependsOn"] == ["dep-1", "dep-2", "dep-3"]

def test_create_task_shaped_execution_prefers_task_depends_on(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "dependsOn": ["legacy-dep"],
                "workflow": {
                    "instructions": "Ship the Temporal integration.",
                    "dependsOn": []
                },
            },
        },
    )

    assert response.status_code == 201
    service.create_execution.assert_awaited_once()
    kwargs = service.create_execution.call_args.kwargs
    assert "dependsOn" not in kwargs["initial_parameters"]["workflow"]

def test_create_task_shaped_execution_applies_default_publish_mode(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    test_client, service, _user = client
    monkeypatch.setattr(settings.workflow, "default_publish_mode", "pr")
    service.create_execution.return_value = _build_execution_record()

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "repository": "MoonLadderStudios/MoonMind",
                "workflow": {
                    "instructions": "Fix the failing workflow.",
                    "runtime": {"mode": "codex"},
                },
            },
        },
    )

    assert response.status_code == 201
    service.create_execution.assert_awaited_once()
    initial_parameters = service.create_execution.call_args.kwargs[
        "initial_parameters"
    ]
    assert initial_parameters["publishMode"] == "pr"
    assert initial_parameters["workflow"]["publish"]["mode"] == "pr"


@pytest.fixture
def saved_settings_client(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    settings_overrides: dict[str, Any],
) -> Iterator[tuple[TestClient, AsyncMock]]:
    """Executions and Settings API sharing one database, as in the deployed app."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from api_service.api.routers import settings as settings_router
    from api_service.auth_providers import get_instance_access
    from api_service.db import base as db_base
    from api_service.db.models import Base, SettingsOverride

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/settings.db")

    async def _create_schema() -> None:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

    asyncio.run(_create_schema())
    session_maker = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db_base, "async_session_maker", session_maker)
    # Read what the Settings API persisted instead of the module's in-memory rows.
    monkeypatch.setattr(
        SettingsCatalogService, "_get_overrides", _PERSISTED_SETTINGS_OVERRIDES
    )

    app = FastAPI()
    app.include_router(router)
    app.include_router(settings_router.router, prefix="/api/v1")
    service = AsyncMock()
    service.create_execution.return_value = _build_execution_record()
    app.dependency_overrides[_get_service] = lambda: service
    app.dependency_overrides[get_instance_access] = lambda: OperatorAdmission(
        via="loopback"
    )

    async def _saved_settings_session():
        # Shape-test storage for every other row; settings rows come from the
        # database the Settings API wrote.
        fake = _artifact_session([])
        fake_execute = fake.execute

        async def execute(statement):
            entity = statement.column_descriptions[0].get("entity")
            if entity is SettingsOverride:
                async with session_maker() as session:
                    return await session.execute(statement)
            return await fake_execute(statement)

        fake.execute = execute
        yield fake

    app.dependency_overrides[get_async_session] = _saved_settings_session
    _override_temporal_client(app)
    _override_user_dependencies(app, is_superuser=False)

    with TestClient(app) as test_client:
        yield test_client, service

    app.dependency_overrides.clear()
    asyncio.run(engine.dispose())


def _save_setting(test_client: TestClient, key: str, value: Any) -> None:
    current = test_client.get("/api/v1/settings/effective")
    assert current.status_code == 200, current.text
    response = test_client.patch(
        "/api/v1/settings",
        json={
            "changes": {key: value},
            "expected_versions": {key: current.json()["values"][key]["value_version"]},
        },
    )
    assert response.status_code == 200, response.text


@pytest.mark.parametrize("saved_mode", ["none", "branch"])
def test_saved_default_publish_mode_applies_to_omitted_submission(
    saved_settings_client: tuple[TestClient, AsyncMock],
    monkeypatch: pytest.MonkeyPatch,
    saved_mode: str,
) -> None:
    """MoonLadderStudios/MoonMind#5514: Settings' Default Publish Mode is used."""
    test_client, service = saved_settings_client
    monkeypatch.setattr(settings.workflow, "default_publish_mode", "pr")
    _save_setting(test_client, "workflow.default_publish_mode", saved_mode)

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "repository": "MoonLadderStudios/MoonMind",
                "workflow": {
                    "instructions": "Fix the failing workflow.",
                    "runtime": {"mode": "codex"},
                },
            },
        },
    )

    assert response.status_code == 201, response.text
    initial_parameters = service.create_execution.call_args.kwargs[
        "initial_parameters"
    ]
    assert initial_parameters["publishMode"] == saved_mode
    assert initial_parameters["workflow"]["publish"]["mode"] == saved_mode


def test_saved_default_publish_mode_admits_revision_pinned_omitted_submission(
    saved_settings_client: tuple[TestClient, AsyncMock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The revision check and admission read the same saved publish default."""
    test_client, service = saved_settings_client
    monkeypatch.setattr(settings.workflow, "default_publish_mode", "pr")
    _save_setting(test_client, "workflow.default_publish_mode", "none")

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "repository": {
                    "provider": "git",
                    "connectionRef": "repository-connection:git-default",
                    "repository": {"name": "Moon/Mind"},
                    "branch": {"name": "main"},
                    "revision": {"kind": "git_commit", "commitSha": "abcdef012345"},
                },
                "targetRuntime": "codex",
                "workflow": {"instructions": "Inspect an immutable revision."},
            },
        },
    )

    assert response.status_code == 201, response.text
    assert (
        service.create_execution.call_args.kwargs["initial_parameters"][
            "publishMode"
        ]
        == "none"
    )


def test_saved_default_publish_mode_keeps_explicit_and_auto_capable_modes(
    saved_settings_client: tuple[TestClient, AsyncMock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The saved fallback never overrides an authored mode or a Skill's Auto."""
    test_client, service = saved_settings_client
    monkeypatch.setattr(settings.workflow, "default_publish_mode", "pr")
    _save_setting(test_client, "workflow.default_publish_mode", "none")

    explicit = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "repository": "MoonLadderStudios/MoonMind",
                "publishMode": "branch",
                "workflow": {
                    "instructions": "Push a branch.",
                    "runtime": {"mode": "codex"},
                },
            },
        },
    )
    assert explicit.status_code == 201, explicit.text
    assert (
        service.create_execution.call_args.kwargs["initial_parameters"][
            "publishMode"
        ]
        == "branch"
    )

    auto_capable = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "repository": "MoonLadderStudios/MoonMind",
                "workflow": {
                    "instructions": "Resolve the pull request.",
                    "runtime": {"mode": "codex"},
                    "skill": {"name": "pr-resolver"},
                    "inputs": {"repo": "MoonLadderStudios/MoonMind", "pr": 123},
                },
            },
        },
    )
    assert auto_capable.status_code == 201, auto_capable.text
    assert (
        service.create_execution.call_args.kwargs["initial_parameters"][
            "publishMode"
        ]
        == "auto"
    )


def test_create_task_shaped_execution_allows_jira_orchestrate_pr_publish(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "repository": "MoonLadderStudios/MoonMind",
                "publishMode": "pr",
                "workflow": {
                    "instructions": "Run Jira Orchestrate for THOR-352.",
                    "tool": {"type": "skill", "name": "jira-orchestrate"},
                    "skill": {"id": "jira-orchestrate"},
                    "runtime": {"mode": "codex"},
                    "publish": {"mode": "pr"},
                },
            },
        },
    )

    assert response.status_code == 201
    service.create_execution.assert_awaited_once()
    initial_parameters = service.create_execution.call_args.kwargs[
        "initial_parameters"
    ]
    assert initial_parameters["publishMode"] == "pr"
    assert initial_parameters["workflow"]["publish"]["mode"] == "pr"


def test_create_task_shaped_execution_preserves_pr_base_branch(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "repository": "MoonLadderStudios/MoonMind",
                "publishMode": "pr",
                "workflow": {
                    "instructions": "Run Jira Orchestrate for MM-825.",
                    "tool": {"type": "skill", "name": "jira-orchestrate"},
                    "runtime": {"mode": "codex"},
                    "git": {"branch": "main"},
                    "publish": {"mode": "pr"},
                },
            },
        },
    )

    assert response.status_code == 201
    service.create_execution.assert_awaited_once()
    initial_parameters = service.create_execution.call_args.kwargs[
        "initial_parameters"
    ]
    assert initial_parameters["publishMode"] == "pr"
    assert initial_parameters["workflow"]["git"] == {"branch": "main"}


def test_create_task_shaped_execution_rejects_generated_jira_pr_head_as_base_branch(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "repository": "MoonLadderStudios/MoonMind",
                "publishMode": "pr",
                "workflow": {
                    "instructions": "Run Jira Orchestrate for MM-825.",
                    "tool": {"type": "skill", "name": "jira-orchestrate"},
                    "runtime": {"mode": "codex"},
                    "git": {"branch": "moonmind/jira-orchestrate-mm-825"},
                    "publish": {"mode": "pr"},
                },
            },
        },
    )

    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "invalid_execution_request"
    assert "PR base branch" in response.json()["detail"]["message"]
    service.create_execution.assert_not_awaited()


def test_create_task_shaped_execution_rejects_generated_jira_pr_head_in_publish_base(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "repository": "MoonLadderStudios/MoonMind",
                "publishMode": "pr",
                "workflow": {
                    "instructions": "Run Jira Orchestrate for MM-825.",
                    "tool": {"type": "skill", "name": "jira-orchestrate"},
                    "runtime": {"mode": "codex"},
                    "git": {"branch": "main"},
                    "publish": {
                        "mode": "pr",
                        "prBaseBranch": "moonmind/jira-orchestrate-mm-825",
                    },
                },
            },
        },
    )

    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "invalid_execution_request"
    assert (
        "payload.workflow.publish.prBaseBranch"
        in response.json()["detail"]["message"]
    )
    service.create_execution.assert_not_awaited()


@pytest.mark.parametrize(
    "branch",
    [
        "run-jira-orchestrate-for-mm-824-complete-8ad823ae",
        "jira-implement-mm-697",
    ],
)
def test_create_task_shaped_execution_rejects_runtime_generated_jira_pr_head_names(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
    branch: str,
) -> None:
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "repository": "MoonLadderStudios/MoonMind",
                "publishMode": "pr",
                "workflow": {
                    "instructions": "Run Jira Orchestrate for MM-824.",
                    "tool": {"type": "skill", "name": "jira-orchestrate"},
                    "runtime": {"mode": "codex"},
                    "git": {"branch": branch},
                    "publish": {"mode": "pr"},
                },
            },
        },
    )

    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "invalid_execution_request"
    assert "payload.workflow.git.branch" in response.json()["detail"]["message"]
    service.create_execution.assert_not_awaited()


def test_create_task_shaped_execution_allows_jira_orchestrate_first_step_skill_pr_publish(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "repository": "MoonLadderStudios/MoonMind",
                "publishMode": "pr",
                "workflow": {
                    "instructions": "Run Jira Orchestrate for THOR-352.",
                    "tool": {"type": "skill", "name": "jira-issue-updater"},
                    "skill": {"id": "jira-issue-updater"},
                    "runtime": {"mode": "codex"},
                    "publish": {"mode": "pr"},
                    "steps": [
                        {
                            "id": "tpl:jira-orchestrate:1:01",
                            "title": "Move Jira issue",
                            "instructions": "Transition THOR-352 to In Progress.",
                            "skill": {"id": "jira-issue-updater", "args": {}},
                        }
                    ],
                    "appliedStepTemplates": [
                        {
                            "slug": "jira-orchestrate",
                            "stepIds": ["tpl:jira-orchestrate:1:01"],
                        }
                    ],
                },
            },
        },
    )

    assert response.status_code == 201, response.json()
    service.create_execution.assert_awaited_once()
    initial_parameters = service.create_execution.call_args.kwargs[
        "initial_parameters"
    ]
    assert initial_parameters["publishMode"] == "pr"
    assert initial_parameters["workflow"]["publish"]["mode"] == "pr"
    assert initial_parameters["workflow"]["skill"]["name"] == "jira-issue-updater"


def test_create_task_shaped_execution_allows_pr_publish_for_jira_updater(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "repository": "MoonLadderStudios/MoonMind",
                "publishMode": "pr",
                "workflow": {
                    "title": (
                        "Change Jira issue MM-657 to status In Progress before "
                        "implementation starts."
                    ),
                    "instructions": (
                        "Change Jira issue MM-657 to status In Progress before "
                        "implementation starts."
                    ),
                    "tool": {"type": "skill", "name": "jira-issue-updater"},
                    "skill": {"id": "jira-issue-updater"},
                    "runtime": {"mode": "claude_code"},
                    "publish": {"mode": "pr"},
                },
            },
        },
    )

    assert response.status_code == 201, response.json()
    initial_parameters = service.create_execution.call_args.kwargs[
        "initial_parameters"
    ]
    assert initial_parameters["publishMode"] == "pr"
    assert initial_parameters["workflow"]["publish"]["mode"] == "pr"


def test_create_task_shaped_execution_defaults_jira_updater_publish_none(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "repository": "MoonLadderStudios/MoonMind",
                "publishMode": "pr",
                "workflow": {
                    "title": "Change Jira issue MM-657 to status In Progress.",
                    "instructions": "Change Jira issue MM-657 to status In Progress.",
                    "tool": {"type": "skill", "name": "jira-issue-updater"},
                    "runtime": {"mode": "claude_code"},
                },
            },
        },
    )

    assert response.status_code == 201
    initial_parameters = service.create_execution.call_args.kwargs[
        "initial_parameters"
    ]
    assert initial_parameters["publishMode"] == "none"
    assert initial_parameters["workflow"]["publish"]["mode"] == "none"


def test_create_task_shaped_execution_allows_jira_orchestrate_publish_none(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "repository": "MoonLadderStudios/MoonMind",
                "publishMode": "none",
                "workflow": {
                    "instructions": "Run Jira Orchestrate for THOR-352.",
                    "tool": {"type": "skill", "name": "jira-orchestrate"},
                    "skill": {"id": "jira-orchestrate"},
                    "runtime": {"mode": "codex"},
                    "publish": {"mode": "none"},
                },
            },
        },
    )

    assert response.status_code == 201
    initial_parameters = service.create_execution.call_args.kwargs[
        "initial_parameters"
    ]
    assert initial_parameters["publishMode"] == "none"
    assert initial_parameters["workflow"]["publish"]["mode"] == "none"
    assert initial_parameters["requiredCapabilities"] == []

def test_create_task_shaped_execution_preserves_report_output_contract(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "repository": "MoonLadderStudios/MoonMind",
                "reportOutput": {
                    "enabled": True,
                    "required": True,
                    "reportType": "integration_test_report",
                    "title": "Integration test report",
                },
                "workflow": {
                    "instructions": "Run the integration test suite.",
                    "runtime": {"mode": "codex"},
                    "publish": {"mode": "none"},
                },
            },
        },
    )

    assert response.status_code == 201
    initial_parameters = service.create_execution.call_args.kwargs[
        "initial_parameters"
    ]
    assert initial_parameters["reportOutput"] == {
        "enabled": True,
        "required": True,
        "reportType": "integration_test_report",
        "title": "Integration test report",
    }
    assert initial_parameters["workflow"]["reportOutput"] == initial_parameters[
        "reportOutput"
    ]
    task_instructions = initial_parameters["workflow"]["instructions"]
    assert "MoonMind report output contract" in task_instructions
    assert "answer that request directly in the final report body" in task_instructions


def test_create_task_report_output_defaults_primary_path_to_markdown_suffix(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "repository": "MoonLadderStudios/MoonMind",
                "reportOutput": {
                    "enabled": True,
                    "required": True,
                    "reportType": "agent_run_report",
                    "primaryPath": "reports/final-report",
                },
                "workflow": {
                    "instructions": "Generate a report.",
                    "runtime": {"mode": "codex"},
                    "publish": {"mode": "none"},
                },
            },
        },
    )

    assert response.status_code == 201
    initial_parameters = service.create_execution.call_args.kwargs[
        "initial_parameters"
    ]
    assert (
        initial_parameters["reportOutput"]["primaryPath"]
        == "reports/final-report.md"
    )
    assert (
        "Also write the same report to `reports/final-report.md`"
        in initial_parameters["workflow"]["instructions"]
    )


def test_create_task_report_output_rejects_primary_path_over_limit_after_suffix(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client
    primary_path = "a" * 512

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "repository": "MoonLadderStudios/MoonMind",
                "reportOutput": {
                    "enabled": True,
                    "required": True,
                    "reportType": "agent_run_report",
                    "primaryPath": primary_path,
                },
                "workflow": {
                    "instructions": "Generate a report.",
                    "runtime": {"mode": "codex"},
                    "publish": {"mode": "none"},
                },
            },
        },
    )

    assert response.status_code == 422
    assert response.json()["detail"]["message"] == (
        "reportOutput.primaryPath must be 512 characters or fewer."
    )
    service.create_execution.assert_not_awaited()


def test_create_task_report_output_preserves_explicit_primary_path_suffix(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "repository": "MoonLadderStudios/MoonMind",
                "reportOutput": {
                    "enabled": True,
                    "required": True,
                    "reportType": "agent_run_report",
                    "primaryPath": "reports/final-report.txt",
                },
                "workflow": {
                    "instructions": "Generate a report.",
                    "runtime": {"mode": "codex"},
                    "publish": {"mode": "none"},
                },
            },
        },
    )

    assert response.status_code == 201
    initial_parameters = service.create_execution.call_args.kwargs[
        "initial_parameters"
    ]
    assert (
        initial_parameters["reportOutput"]["primaryPath"]
        == "reports/final-report.txt"
    )


def test_create_task_shaped_execution_prefers_task_publish_mode_alias_over_top_publish(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "repository": "MoonLadderStudios/MoonMind",
                "publish": {
                    "mode": "branch",
                    "commitMessage": "Top-level publish details",
                },
                "workflow": {
                    "instructions": "Fix the failing workflow.",
                    "runtime": {"mode": "codex"},
                    "publish_mode": "none",
                },
            },
        },
    )

    assert response.status_code == 201
    initial_parameters = service.create_execution.call_args.kwargs[
        "initial_parameters"
    ]
    assert initial_parameters["publishMode"] == "none"
    assert initial_parameters["workflow"]["publish"] == {
        "mode": "none",
        "commitMessage": "Top-level publish details",
    }

def test_create_task_shaped_execution_rejects_falsy_non_string_publish_mode(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "repository": "MoonLadderStudios/MoonMind",
                "publishMode": False,
                "workflow": {
                    "instructions": "Fix the failing workflow.",
                    "runtime": {"mode": "codex"},
                },
            },
        },
    )

    assert response.status_code == 422
    assert response.json()["detail"]["message"] == (
        "publish.mode must be one of: auto, branch, none, pr"
    )
    service.create_execution.assert_not_awaited()

def test_create_task_shaped_execution_preserves_remediation_payload(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()
    normal_create_remediation = {
        "target": {"workflowId": "mm:target-workflow", "runId": "target-run"},
        "mode": "snapshot",
        "authorityMode": "observe_only",
        "evidencePolicy": {"includeStepLedger": True, "tailLines": 2000},
        "trigger": {"type": "manual"},
    }

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "repository": "MoonLadderStudios/MoonMind",
                "workflow": {
                    "instructions": "Investigate the failed run.",
                    "runtime": {"mode": "codex"},
                    # What normal Create submits (MoonLadderStudios/MoonMind#5157).
                    "remediation": normal_create_remediation,
                },
            },
        },
    )

    assert response.status_code == 201
    service.create_execution.assert_awaited_once()
    kwargs = service.create_execution.call_args.kwargs
    assert (
        kwargs["initial_parameters"]["workflow"]["remediation"]
        == normal_create_remediation
    )

def test_create_task_shaped_execution_preserves_malformed_remediation_for_service_validation(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "repository": "MoonLadderStudios/MoonMind",
                "workflow": {
                    "instructions": "Investigate the failed run.",
                    "runtime": {"mode": "codex"},
                    "remediation": "mm:target-workflow",
                },
            },
        },
    )

    assert response.status_code == 201
    service.create_execution.assert_awaited_once()
    kwargs = service.create_execution.call_args.kwargs
    assert kwargs["initial_parameters"]["workflow"]["remediation"] == "mm:target-workflow"

def test_create_remediation_convenience_route_expands_to_task_create_contract(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()

    response = test_client.post(
        "/api/executions/mm:target-workflow/remediation",
        json={
            "repository": "MoonLadderStudios/MoonMind",
            "instructions": "Investigate the target execution.",
            "runtime": {"mode": "codex"},
            "remediation": {
                "mode": "snapshot",
                "authorityMode": "observe_only",
                "trigger": {"type": "manual"},
            },
        },
    )

    assert response.status_code == 201
    service.create_execution.assert_awaited_once()
    kwargs = service.create_execution.call_args.kwargs
    assert kwargs["workflow_type"] == "MoonMind.UserWorkflow"
    assert kwargs["initial_parameters"]["workflow"]["instructions"] == (
        "Investigate the target execution."
    )
    assert kwargs["initial_parameters"]["workflow"]["runtime"] == {
        "mode": "codex_cli",
        "providerProfileRef": "test-codex_cli",
    }
    assert kwargs["initial_parameters"]["workflow"]["remediation"] == {
        "target": {"workflowId": "mm:target-workflow"},
        "mode": "snapshot",
        "authorityMode": "observe_only",
        "trigger": {"type": "manual"},
    }
    assert kwargs["initial_parameters"]["publishMode"] == "pr"
    assert kwargs["initial_parameters"]["workflow"]["publish"]["mode"] == "pr"


def test_create_remediation_preserves_authored_omnigent_plan_selection(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, _service, user = client
    create_from_workflow = AsyncMock(
        return_value=_serialize_execution(
            _build_execution_record(owner_id=str(user.id)), user=user
        )
    )

    with patch.object(
        executions_module,
        "_create_execution_from_workflow_request",
        new=create_from_workflow,
    ):
        response = test_client.post(
            "/api/executions/mm:target-workflow/remediation",
            json={
                "repository": "MoonLadderStudios/MoonMind",
                "instructions": "Repair through the selected OpenCode authority.",
                "targetRuntime": "omnigent",
                "runtime": {"mode": "omnigent"},
                "agentProfile": {
                    "profileId": "opencode-default",
                    "providerProfileRef": "opencode-go-default",
                },
                "omnigent": {
                    "executionTargetRef": "omnigent-opencode@1",
                    "launchPolicyRef": "opencode-on-demand@1",
                },
                "remediation": {
                    "mode": "snapshot",
                    "authorityMode": "observe_only",
                    "trigger": {"type": "manual"},
                },
            },
        )

    assert response.status_code == 201, response.text
    request = create_from_workflow.await_args.kwargs["request"]
    assert request.payload["targetRuntime"] == "omnigent"
    assert request.payload["agentProfile"] == {
        "profileId": "opencode-default",
        "providerProfileRef": "opencode-go-default",
    }
    assert request.payload["omnigent"] == {
        "executionTargetRef": "omnigent-opencode@1",
        "launchPolicyRef": "opencode-on-demand@1",
    }
    assert request.payload["workflow"]["remediation"]["target"] == {
        "workflowId": "mm:target-workflow"
    }


def test_create_remediation_convenience_route_uses_top_level_overrides(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client
    test_client.app.dependency_overrides[get_async_session] = lambda: _artifact_session([])
    scheduled_for = datetime.now(UTC) + timedelta(minutes=5)
    record = _build_execution_record(state=MoonMindWorkflowState.SCHEDULED)
    record.scheduled_for = scheduled_for
    service.create_execution.return_value = record

    response = test_client.post(
        "/api/executions/mm:target-workflow/remediation",
        json={
            "repository": "MoonLadderStudios/MoonMind",
            "priority": 7,
            "maxAttempts": 5,
            "schedule": {
                "mode": "once",
                "scheduledFor": scheduled_for.isoformat(),
            },
            "instructions": "Top-level instructions",
            "runtime": {"mode": "codex"},
            "publish_mode": "none",
            "remediation": {
                "mode": "snapshot",
                "authorityMode": "observe_only",
                "trigger": {"type": "manual"},
            },
            "workflow": {
                "instructions": "Nested instructions",
                "runtime": {"mode": "claude_code"},
                "remediation": {
                    "mode": "snapshot_then_follow",
                    "authorityMode": "limited_write",
                },
            },
        },
    )

    assert response.status_code == 201
    called_kwargs = service.create_execution.await_args.kwargs
    initial_parameters = called_kwargs["initial_parameters"]
    assert called_kwargs["scheduled_for"] == scheduled_for
    assert initial_parameters["priority"] == 7
    assert initial_parameters["maxAttempts"] == 5
    assert initial_parameters["workflow"]["instructions"] == "Top-level instructions"
    assert initial_parameters["workflow"]["runtime"] == {
        "mode": "codex_cli",
        "providerProfileRef": "test-codex_cli",
    }
    assert initial_parameters["workflow"]["remediation"] == {
        "target": {"workflowId": "mm:target-workflow"},
        "mode": "snapshot",
        "authorityMode": "observe_only",
        "trigger": {"type": "manual"},
    }
    assert initial_parameters["publishMode"] == "none"
    assert initial_parameters["workflow"]["publish"]["mode"] == "none"

def test_create_remediation_convenience_route_rejects_malformed_remediation(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client

    response = test_client.post(
        "/api/executions/mm:target-workflow/remediation",
        json={
            "repository": "MoonLadderStudios/MoonMind",
            "instructions": "Investigate the target execution.",
            "remediation": "mm:target-workflow",
        },
    )

    assert response.status_code == 422
    assert response.json()["detail"] == {
        "code": "invalid_execution_request",
        "message": "workflow.remediation must be an object",
    }
    service.create_execution.assert_not_awaited()

def test_list_remediations_for_target_returns_compact_inbound_links(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, user = client
    now = datetime.now(UTC)
    service.describe_execution.return_value = _build_execution_record(
        owner_id=str(user.id)
    )
    service.list_remediations_for_target.return_value = [
        SimpleNamespace(
            remediation_workflow_id="mm:remediation-1",
            remediation_run_id="run-remediation-1",
            target_workflow_id="mm:target-workflow",
            target_run_id="run-target",
            mode="snapshot_then_follow",
            authority_mode="approval_gated",
            status="awaiting_approval",
            active_lock_scope="target_execution",
            active_lock_holder="mm:remediation-1",
            latest_action_summary="Proposed session interrupt",
            outcome=None,
            verification_outcome=None,
            context_artifact_ref="art_context",
            created_at=now,
            updated_at=now,
        )
    ]

    with (
        patch.object(
            executions_module,
            "_attach_remediation_capability_projection",
            new=AsyncMock(),
        ),
        patch.object(
            executions_module,
            "remediation_link_capabilities",
            return_value=(),
        ),
    ):
        response = test_client.get(
            "/api/executions/mm:target-workflow/remediations",
            params={"direction": "inbound"},
        )

    assert response.status_code == 200
    assert response.json() == {
        "direction": "inbound",
        "items": [
            {
                "remediationWorkflowId": "mm:remediation-1",
                "remediationRunId": "run-remediation-1",
                "targetWorkflowId": "mm:target-workflow",
                "targetRunId": "run-target",
                "mode": "snapshot_then_follow",
                "authorityMode": "approval_gated",
                "status": "awaiting_approval",
                "activeLockScope": "target_execution",
                "activeLockHolder": "mm:remediation-1",
                "latestActionSummary": "Proposed session interrupt",
                "deliveryStatus": None,
                "verificationOutcome": None,
                "resolution": None,
                "contextArtifactRef": "art_context",
                "selectedSteps": None,
                "currentTargetState": None,
                "allowedActions": [],
                "actionCapabilities": [],
                "evidenceDegraded": None,
                "unavailableEvidenceClasses": None,
                "liveObservation": None,
                "lockOutcome": None,
                "approvalState": {
                    "requestId": "mm:remediation-1:approval",
                    "actionKind": None,
                    "riskTier": None,
                    "preconditions": None,
                    "blastRadius": None,
                    "decision": "pending",
                    "decisionActor": None,
                    "decisionAt": None,
                    "canDecide": True,
                    "auditRef": None,
                },
                "checkpointBranches": [],
                "createdAt": now.isoformat().replace("+00:00", "Z"),
                "updatedAt": now.isoformat().replace("+00:00", "Z"),
            }
        ],
    }
    service.list_remediations_for_target.assert_awaited_once_with("mm:target-workflow")
    service.list_remediation_targets.assert_not_called()

def test_list_remediations_for_remediation_returns_compact_outbound_links(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, user = client
    now = datetime.now(UTC)
    service.describe_execution.return_value = _build_execution_record(
        owner_id=str(user.id)
    )
    service.list_remediation_targets.return_value = [
        SimpleNamespace(
            remediation_workflow_id="mm:remediation-1",
            remediation_run_id="run-remediation-1",
            target_workflow_id="mm:target-workflow",
            target_run_id="run-target",
            mode="snapshot",
            authority_mode="observe_only",
            status="created",
            active_lock_scope=None,
            active_lock_holder=None,
            latest_action_summary=None,
            outcome="applied",
            verification_outcome="verified_resolved",
            resolution="resolved",
            context_artifact_ref=None,
            created_at=now,
            updated_at=now,
        )
    ]

    with (
        patch.object(
            executions_module,
            "_attach_remediation_capability_projection",
            new=AsyncMock(),
        ),
        patch.object(
            executions_module,
            "remediation_link_capabilities",
            return_value=(),
        ),
    ):
        response = test_client.get(
            "/api/executions/mm:remediation-1/remediations",
            params={"direction": "outbound"},
        )

    assert response.status_code == 200
    assert response.json()["direction"] == "outbound"
    assert response.json()["items"][0] == {
        "remediationWorkflowId": "mm:remediation-1",
        "remediationRunId": "run-remediation-1",
        "targetWorkflowId": "mm:target-workflow",
        "targetRunId": "run-target",
        "mode": "snapshot",
        "authorityMode": "observe_only",
        "status": "created",
        "activeLockScope": None,
        "activeLockHolder": None,
        "latestActionSummary": None,
        "deliveryStatus": "applied",
        "verificationOutcome": "verified_resolved",
        "resolution": "resolved",
        "contextArtifactRef": None,
        "selectedSteps": None,
        "currentTargetState": None,
        "allowedActions": [],
        "actionCapabilities": [],
        "evidenceDegraded": None,
        "unavailableEvidenceClasses": None,
        "liveObservation": None,
        "lockOutcome": None,
        "approvalState": None,
        "checkpointBranches": [],
        "createdAt": now.isoformat().replace("+00:00", "Z"),
        "updatedAt": now.isoformat().replace("+00:00", "Z"),
    }
    service.list_remediation_targets.assert_awaited_once_with("mm:remediation-1")
    service.list_remediations_for_target.assert_not_called()

def test_list_remediations_for_remediation_returns_rich_operator_metadata(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, user = client
    now = datetime.now(UTC)
    service.describe_execution.return_value = _build_execution_record(
        owner_id=str(user.id)
    )
    service.list_remediation_targets.return_value = [
        SimpleNamespace(
            remediation_workflow_id="mm:remediation-rich",
            remediation_run_id="run-remediation-rich",
            target_workflow_id="mm:target-rich",
            target_run_id="run-target-rich",
            mode="snapshot_then_follow",
            authority_mode="approval_gated",
            status="awaiting_approval",
            active_lock_scope="target_execution",
            active_lock_holder="mm:remediation-rich",
            latest_action_summary="Proposed session interrupt",
            outcome="precondition_failed",
            verification_outcome="still_failed",
            context_artifact_ref="art_context_rich",
            selected_steps=["collect-context", "repair-runtime"],
            current_target_state="awaiting_external",
            allowed_actions=["inspect_context", "request_approval"],
            evidence_degraded=True,
            unavailable_evidence_classes=["runtime_stderr", "provider_snapshot"],
            live_observation={
                "status": "active",
                "label": "Live observation active",
                "sequenceCursor": "stdout:42",
                "reconnectState": "reconnected",
                "epoch": "run-target-rich:2",
                "fallbackReason": "Durable context remains authoritative.",
                "rawPath": "/var/lib/moonmind/raw-context.json",
            },
            lock_outcome={
                "state": "conflict",
                "holder": "mm:remediation-rich",
                "releasedAt": None,
            },
            approval_state={
                "requestId": "approval-rich",
                "actionKind": "session_interrupt",
                "riskTier": "high",
                "preconditions": "Target run is still awaiting an external session.",
                "blastRadius": "One managed runtime session.",
                "decision": "pending",
                "canDecide": True,
                "auditRef": "audit-rich",
            },
            checkpoint_branch_links=[
                {
                    "workflowId": "mm:target-rich",
                    "branchId": "cbr-rich",
                    "branchTurnId": "cbt-rich",
                    "checkpointRef": "artifact://checkpoints/rich",
                    "contextArtifactRef": "art_context_rich",
                    "loopId": "loop-rich",
                    "rootCheckpointRef": "artifact://workspace/C0",
                    "rootWorkspaceDigest": "sha256:root",
                    "headCheckpointRef": "artifact://workspace/C2",
                    "headWorkspaceDigest": "sha256:head",
                    "headStepExecutionId": "step:2",
                    "headAttemptOrdinal": 2,
                    "headVersion": 3,
                    "headStatus": "verified_incomplete",
                    "latestVerificationRef": "artifact://verification/V2",
                    "latestVerificationVerdict": "ADDITIONAL_WORK_NEEDED",
                    "remainingWorkRef": "artifact://verification/V2#remainingWork",
                    "nextActionBaseline": {
                        "checkpointRef": "artifact://workspace/C2",
                        "workspaceDigest": "sha256:head",
                        "headVersion": 3,
                    },
                    "turns": [
                        {
                            "branchTurnId": "cbt-rich",
                            "status": "running",
                            "runtimeAgentRunId": "agent-run-rich",
                            "providerSessionId": "provider-session-rich",
                            "instructionRef": "artifact://instructions/rich",
                            "instructionDigest": "sha256:instructions-rich",
                            "sourceCheckpointRef": "artifact://workspace/C0",
                            "startedAt": "2026-08-12T00:00:01Z",
                            "createdAt": "2026-08-12T00:00:00Z",
                            "updatedAt": "2026-08-12T00:00:01Z",
                            "outputArtifacts": {
                                "output.branch_turn.result.json": "artifact://output/rich"
                            },
                            "comparisonArtifacts": {
                                "comparison.branch_turn.diff.json": "artifact://comparison/rich"
                            },
                        }
                    ],
                }
            ],
            authored_contract={
                "instructions": "Repair the pinned target.",
                "runtime": {"mode": "omnigent"},
            },
            selected_step_evidence=[{"logicalStepId": "collect-context"}],
            context_generated_at="2026-08-12T00:00:00Z",
            context_evidence_availability=[
                {"class": "step_ledger", "status": "available", "bounded": True}
            ],
            context_boundedness={"rawLogBodiesIncluded": False},
            diagnosis_hints=["Target session stopped responding."],
            lifecycle_artifacts=[
                {
                    "artifactRef": "art_summary",
                    "artifactType": "remediation.summary",
                    "status": "complete",
                    "freshness": "durable",
                }
            ],
            latest_action_request={"actionKind": "session.interrupt"},
            latest_action_result={"status": "precondition_failed"},
            lifecycle_summary={"resolution": "operator_required"},
            operator_controls={
                "canCancel": True,
                "canTakeOver": True,
                "canResume": False,
                "paused": False,
            },
            created_at=now,
            updated_at=now,
        )
    ]

    with (
        patch.object(
            executions_module,
            "_attach_remediation_capability_projection",
            new=AsyncMock(),
        ),
        patch.object(
            executions_module,
            "remediation_link_capabilities",
            return_value=(),
        ),
    ):
        response = test_client.get(
            "/api/executions/mm:remediation-rich/remediations",
            params={"direction": "outbound"},
        )

    assert response.status_code == 200
    item = response.json()["items"][0]
    assert item["selectedSteps"] == ["collect-context", "repair-runtime"]
    assert item["verificationOutcome"] == "still_failed"
    assert item["authoredContract"]["runtime"] == {"mode": "omnigent"}
    assert item["selectedStepEvidence"] == [{"logicalStepId": "collect-context"}]
    assert item["contextEvidenceAvailability"][0]["bounded"] is True
    assert item["diagnosisHints"] == ["Target session stopped responding."]
    assert item["lifecycleArtifacts"][0]["artifactType"] == "remediation.summary"
    assert item["latestActionRequest"] == {"actionKind": "session.interrupt"}
    assert item["latestActionResult"] == {"status": "precondition_failed"}
    assert item["lifecycleSummary"] == {"resolution": "operator_required"}
    assert item["operatorControls"]["canTakeOver"] is True
    assert item["currentTargetState"] == "awaiting_external"
    assert item["allowedActions"] == []
    assert item["actionCapabilities"] == []
    assert item["evidenceDegraded"] is True
    assert item["unavailableEvidenceClasses"] == [
        "runtime_stderr",
        "provider_snapshot",
    ]
    assert item["liveObservation"] == {
        "status": "active",
        "label": "Live observation active",
        "sequenceCursor": "stdout:42",
        "reconnectState": "reconnected",
        "epoch": "run-target-rich:2",
        "fallbackReason": "Durable context remains authoritative.",
    }
    assert item["lockOutcome"] == {
        "state": "conflict",
        "holder": "mm:remediation-rich",
        "releasedAt": None,
    }
    assert item["approvalState"] == {
        "requestId": "approval-rich",
        "actionKind": "session_interrupt",
        "riskTier": "high",
        "preconditions": "Target run is still awaiting an external session.",
        "blastRadius": "One managed runtime session.",
        "decision": "pending",
        "decisionActor": None,
        "decisionAt": None,
        "canDecide": True,
        "auditRef": "audit-rich",
    }
    assert item["checkpointBranches"] == [
        {
            "workflowId": "mm:target-rich",
            "branchId": "cbr-rich",
            "branchTurnId": "cbt-rich",
            "operation": None,
            "idempotencyKey": None,
            "checkpointRef": "artifact://checkpoints/rich",
            "contextArtifactRef": "art_context_rich",
            "loopId": "loop-rich",
            "rootCheckpointRef": "artifact://workspace/C0",
            "rootWorkspaceDigest": "sha256:root",
            "headCheckpointRef": "artifact://workspace/C2",
            "headWorkspaceDigest": "sha256:head",
            "headStepExecutionId": "step:2",
            "headAttemptOrdinal": 2,
            "headVersion": 3,
            "headStatus": "verified_incomplete",
            "latestVerificationRef": "artifact://verification/V2",
            "latestVerificationVerdict": "ADDITIONAL_WORK_NEEDED",
            "supersedesCheckpointRef": None,
            "remainingWorkRef": "artifact://verification/V2#remainingWork",
            "nextActionBaseline": {
                "checkpointRef": "artifact://workspace/C2",
                "workspaceDigest": "sha256:head",
                "headVersion": 3,
            },
            "turns": [
                {
                    "branchTurnId": "cbt-rich",
                    "status": "running",
                    "runtimeAgentRunId": "agent-run-rich",
                    "providerSessionId": "provider-session-rich",
                    "instructionRef": "artifact://instructions/rich",
                    "instructionDigest": "sha256:instructions-rich",
                    "sourceCheckpointRef": "artifact://workspace/C0",
                    "startedAt": "2026-08-12T00:00:01Z",
                    "createdAt": "2026-08-12T00:00:00Z",
                    "updatedAt": "2026-08-12T00:00:01Z",
                    "outputArtifacts": {
                        "output.branch_turn.result.json": "artifact://output/rich"
                    },
                    "comparisonArtifacts": {
                        "comparison.branch_turn.diff.json": "artifact://comparison/rich"
                    },
                }
            ],
            "createdAt": None,
        }
    ]
    assert "/var/lib/moonmind/raw-context.json" not in json.dumps(item)
    service.list_remediation_targets.assert_awaited_once_with("mm:remediation-rich")
    service.list_remediations_for_target.assert_not_called()

def test_list_remediations_rejects_unknown_direction(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, user = client
    service.describe_execution.return_value = _build_execution_record(
        owner_id=str(user.id)
    )

    response = test_client.get(
        "/api/executions/mm:target-workflow/remediations",
        params={"direction": "sideways"},
    )

    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "invalid_remediation_direction"

def test_record_remediation_approval_decision_calls_trusted_service(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, user = client
    service.describe_execution.return_value = _build_execution_record(
        owner_id=str(user.id)
    )
    service.record_remediation_approval_decision.return_value = {
        "accepted": True,
        "workflowId": "mm:remediation-1",
        "requestId": "approval-1",
        "decision": "approved",
    }

    response = test_client.post(
        "/api/executions/mm:remediation-1/remediation/approvals/approval-1",
        json={"decision": "approved", "comment": "Reviewed."},
    )

    assert response.status_code == 200
    assert response.json() == {
        "accepted": True,
        "workflowId": "mm:remediation-1",
        "requestId": "approval-1",
        "decision": "approved",
    }
    service.record_remediation_approval_decision.assert_awaited_once_with(
        remediation_workflow_id="mm:remediation-1",
        request_id="approval-1",
        decision="approved",
        comment="Reviewed.",
        actor=user.email,
        actor_can_approve_high_risk=bool(getattr(user, "is_superuser", False)),
    )

def test_record_remediation_approval_decision_rejects_unknown_decision(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, user = client
    service.describe_execution.return_value = _build_execution_record(
        owner_id=str(user.id)
    )

    response = test_client.post(
        "/api/executions/mm:remediation-1/remediation/approvals/approval-1",
        json={"decision": "maybe"},
    )

    assert response.status_code == 422
    assert response.json()["detail"]["code"] == (
        "invalid_remediation_approval_decision"
    )
    service.record_remediation_approval_decision.assert_not_awaited()

def test_create_task_shaped_execution_maps_instructions_and_tool_for_temporal(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "priority": 2,
            "maxAttempts": 4,
            "payload": {
                "repository": "MoonLadderStudios/MoonMind",
                "targetRuntime": "codex",
                "requiredCapabilities": ["git"],
                "workflow": {
                    "instructions": "Fix failing Temporal run.",
                    "runtime": {
                        "mode": "codex",
                        "model": "gpt-5-codex",
                        "effort": "high",
                    },
                    "skill": {
                        "id": "pr-resolver",
                        "args": {"repo": "MoonLadderStudios/MoonMind", "pr": "42"},
                    },
                    "git": {
                        "startingBranch": "feature/resolve-pr",
                        "branch": "codex/pr-resolver",
                    },
                },
            },
        },
    )

    assert response.status_code == 201
    called_kwargs = service.create_execution.await_args.kwargs
    initial_parameters = called_kwargs["initial_parameters"]

    assert initial_parameters["instructions"] == "Fix failing Temporal run."
    assert initial_parameters["workflow"]["tool"]["type"] == "skill"
    assert initial_parameters["workflow"]["tool"]["name"] == "pr-resolver"
    assert "version" not in initial_parameters["workflow"]["tool"]
    assert initial_parameters["workflow"]["inputs"] == {
        "repo": "MoonLadderStudios/MoonMind",
        "pr": "42",
    }
    assert initial_parameters["workflow"]["skill"] == {
        "name": "pr-resolver",
    }
    assert initial_parameters["workflow"]["git"] == {
        "startingBranch": "feature/resolve-pr",
        "branch": "codex/pr-resolver",
    }


def test_create_workflow_omnigent_browser_payload_persists_canonical_intent(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    """Exercise the exact Create page request through POST /api/executions."""

    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()
    provider_profile = SimpleNamespace(
        profile_id="codex-openai-oauth", provider_id="openai", runtime_id="codex_cli",
        default_model="vendor/" + "future-model-" * 16,
        default_effort="future-provider-effort",
    )
    db_session = _ProfileRouteSession(provider_profile)
    test_client.app.dependency_overrides[get_async_session] = lambda: db_session
    snapshot = {
        "schemaVersion": "moonmind.omnigent-agent-profile-snapshot.v1",
        "profileId": "omnigent-bootstrap-default",
        "version": 1,
        "digest": "sha256:" + "a" * 64,
        "providerProfileRef": "codex-openai-oauth",
        "executionProfileRef": "omnigent-codex@1",
        "launchPolicyRef": "codex-on-demand@1",
        "agentId": "upstream-codex-agent",
        "document": {
            "model": {"settings": {}},
            "rag": {},
            "capture": {"stream": True},
            "workspace": {"mutation": "allowed"},
        },
    }
    profile_resolver = AsyncMock(return_value=snapshot)
    plan_binding = OmnigentExecutionPlanBinding(
        planRef="omnigent-execution-plan:sha256:" + "b" * 64,
        planDigest="sha256:" + "b" * 64,
        planArtifactRef="art_codex_plan",
        taskInputSnapshotRef="art_codex_task",
        taskInputSnapshotDigest="sha256:" + "c" * 64,
    )
    compiled_plan = _compiled_plan_result(
        binding=plan_binding,
        artifact_refs=("art_profile", "art_skills", "art_codex_plan"),
        resolved_skillset_ref="art_skills",
    )
    with (
        patch(
            "api_service.api.routers.executions."
            "resolve_default_agent_profile_snapshot",
            new=profile_resolver,
        ),
        patch(
            "api_service.services.omnigent_execution_plan_service."
            "persist_json_artifact",
            new=AsyncMock(
                return_value=("art_codex_task", "sha256:" + "c" * 64)
            ),
        ),
        patch(
            "api_service.services.omnigent_execution_plan_service."
            "compile_and_persist_execution_plan",
            new=AsyncMock(return_value=compiled_plan),
        ),
        patch(
            "api_service.api.routers.executions.get_temporal_artifact_service",
            return_value=SimpleNamespace(),
        ),
    ):
        response = test_client.post(
            "/api/executions",
            json={
                "type": "task",
                "payload": {
                    "repository": "MoonLadderStudios/MoonMind",
                    "targetRuntime": "omnigent",
                    "omnigent": {
                        "executionTargetRef": "omnigent-codex@1",
                        "launchPolicyRef": "codex-on-demand@1",
                    },
                    "task": {
                        "instructions": "Make the bounded deterministic change.",
                        "git": {"branch": "main"},
                        "runtime": {"mode": "omnigent"},
                    },
                },
            },
        )

    assert response.status_code == 201, response.text
    initial_parameters = service.create_execution.await_args.kwargs[
        "initial_parameters"
    ]
    assert initial_parameters["targetRuntime"] == "omnigent"
    assert initial_parameters["requestType"] == "task"
    assert initial_parameters["model"] == provider_profile.default_model
    assert initial_parameters["effort"] == provider_profile.default_effort
    assert initial_parameters["omnigent"] == {
        "executionTargetRef": "omnigent-codex@1",
        "launchPolicyRef": "codex-on-demand@1",
    }
    assert initial_parameters["workflow"]["runtime"] == {
        "mode": "omnigent",
        "providerProfileRef": provider_profile.profile_id,
    }
    assert initial_parameters["workflow"]["git"] == {"branch": "main"}
    assert initial_parameters["agentProfileSnapshot"] == snapshot
    assert initial_parameters["omnigentExecutionPlan"]["planRef"] == (
        plan_binding.plan_ref
    )
    assert profile_resolver.await_args.kwargs["launch_policy_ref"] == (
        "codex-on-demand@1"
    )
    assert initial_parameters["instructions"] == (
        "Make the bounded deterministic change."
    )
    serialized = json.dumps(initial_parameters)
    assert all(
        forbidden not in serialized
        for forbidden in (
            "hostId",
            "leaseId",
            "registrationToken",
            "direct_codex",
        )
    )

def test_create_task_shaped_execution_preserves_skill_intent(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "repository": "MoonLadderStudios/MoonMind",
                "workflow": {
                    "instructions": "Improve managed-session execution.",
                    "runtime": {"mode": "codex"},
                    "skills": {
                        "sets": ["deployment-default", "execution-quality"],
                        "include": [{"name": "moonmind-doc-writer"}],
                        "exclude": ["legacy-runner"],
                        "materializationMode": "hybrid",
                    },
                    "steps": [
                        {
                            "id": "review",
                            "instructions": "Review the execution contract.",
                            "skills": {
                                "sets": ["docs-review"],
                                "include": [{"name": "architecture-review"}],
                            },
                        }
                    ],
                },
            },
        },
    )

    assert response.status_code == 201
    initial_parameters = service.create_execution.await_args.kwargs[
        "initial_parameters"
    ]

    assert initial_parameters["workflow"]["skills"] == {
        "sets": ["deployment-default", "execution-quality"],
        "include": [{"name": "moonmind-doc-writer"}],
        "exclude": ["legacy-runner"],
        "materializationMode": "hybrid",
    }
    assert initial_parameters["workflow"]["steps"][0]["skills"] == {
        "sets": ["docs-review"],
        "include": [{"name": "architecture-review"}],
    }

@pytest.mark.parametrize(
    ("container", "field", "value"),
    [
        ("workflow", "proposeTasks", True),
        ("workflow", "proposalPolicy", {}),
        ("payload", "propose_tasks", False),
        ("payload", "proposal_policy", {}),
    ],
)
def test_create_task_shaped_execution_rejects_removed_follow_up_fields(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
    container: str,
    field: str,
    value: object,
) -> None:
    test_client, service, _user = client
    payload: dict[str, object] = {
        "workflow": {"instructions": "Run the requested work."}
    }
    target = payload if container == "payload" else payload["workflow"]
    assert isinstance(target, dict)
    target[field] = value

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": payload,
        },
    )

    assert response.status_code == 422
    canonical = "proposeTasks" if "propose" in field else "proposalPolicy"
    expected_container = "payload" if container == "payload" else "workflow"
    assert (
        f"{expected_container}.{canonical} has been removed"
        in response.json()["detail"]["message"]
    )
    service.create_execution.assert_not_awaited()

def test_create_task_shaped_execution_accepts_provider_profile_alias() -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    mock_service.create_execution.return_value = _build_execution_record()
    app.dependency_overrides[_get_service] = lambda: mock_service
    profile = SimpleNamespace(
        profile_id="codex-provider-profile",
        runtime_id="codex_cli",
        default_model="gpt-5-codex",
    )
    app.dependency_overrides[get_async_session] = lambda: _ProfileRouteSession(profile)
    _override_temporal_client(app)
    _override_user_dependencies(app, is_superuser=False)

    with TestClient(app) as test_client:
        response = test_client.post(
            "/api/executions",
            json={
                "type": "workflow",
                "payload": {
                    "repository": "MoonLadderStudios/MoonMind",
                    "targetRuntime": "codex",
                    "workflow": {
                        "instructions": "Fix failing Temporal run.",
                        "runtime": {
                            "mode": "codex",
                            "providerProfile": "codex-provider-profile",
                        },
                    },
                },
            },
        )

    assert response.status_code == 201
    initial_parameters = mock_service.create_execution.await_args.kwargs["initial_parameters"]
    assert initial_parameters["profileId"] == "codex-provider-profile"
    assert initial_parameters["model"] == "gpt-5-codex"
    assert initial_parameters["modelSource"] == "provider_profile_default"
    app.dependency_overrides.clear()


def test_create_task_shaped_execution_resolves_model_tier_against_profile() -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    mock_service.create_execution.return_value = _build_execution_record()
    app.dependency_overrides[_get_service] = lambda: mock_service
    profile = SimpleNamespace(
        profile_id="codex-provider-profile",
        runtime_id="codex_cli",
        default_model=None,
        default_effort=None,
        model_tiers=[
            {"label": "Review", "model": "gpt-5-mini", "effort": "low"},
            {"label": "Implement", "model": "gpt-5.5", "effort": "high"},
        ],
        default_model_tier=1,
    )
    app.dependency_overrides[get_async_session] = lambda: _ProfileRouteSession(profile)
    _override_temporal_client(app)
    _override_user_dependencies(app, is_superuser=False)

    with TestClient(app) as test_client:
        response = test_client.post(
            "/api/executions",
            json={
                "type": "workflow",
                "payload": {
                    "repository": "MoonLadderStudios/MoonMind",
                    "targetRuntime": "codex",
                    "workflow": {
                        "instructions": "Implement MM-1170.",
                        "runtime": {
                            "mode": "codex",
                            "providerProfile": "codex-provider-profile",
                            "modelTier": 2,
                        },
                    },
                },
            },
        )

    assert response.status_code == 201
    initial_parameters = mock_service.create_execution.await_args.kwargs[
        "initial_parameters"
    ]
    assert initial_parameters["model"] == "gpt-5.5"
    assert initial_parameters["effort"] == "high"
    assert initial_parameters["modelSource"] == "requested_tier"
    assert initial_parameters["modelTierResolution"] == {
        "requestedModelTier": 2,
        "effectiveModelTier": 2,
        "tierLabel": "Implement",
        "fallbackReason": None,
        "resolvedModel": "gpt-5.5",
        "resolvedEffort": "high",
        "modelSource": "requested_tier",
        "effortSource": "requested_tier",
        "effortApplicationStatus": "unknown",
        "previewMismatch": False,
        "providerProfileId": "codex-provider-profile",
    }
    app.dependency_overrides.clear()


def test_create_task_shaped_execution_records_tier_preview_mismatch() -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    mock_service.create_execution.return_value = _build_execution_record()
    app.dependency_overrides[_get_service] = lambda: mock_service
    profile = SimpleNamespace(
        profile_id="codex-provider-profile",
        profile_version=42,
        runtime_id="codex_cli",
        default_model="legacy-default",
        default_model_tier=1,
        model_tiers=[
            {
                "label": "Plan",
                "model": "codex-plan-current",
                "effort": "low",
            },
            {
                "label": "Implement",
                "model": "codex-implement-current",
                "effort": "high",
            },
        ],
    )
    app.dependency_overrides[get_async_session] = lambda: _ProfileRouteSession(profile)
    _override_temporal_client(app)
    _override_user_dependencies(app, is_superuser=False)

    with TestClient(app) as test_client:
        response = test_client.post(
            "/api/executions",
            json={
                "type": "workflow",
                "payload": {
                    "repository": "MoonLadderStudios/MoonMind",
                    "targetRuntime": "codex",
                    "workflow": {
                        "instructions": "Run with a stale advisory preview.",
                        "runtime": {
                            "mode": "codex",
                            "providerProfile": "codex-provider-profile",
                            "modelTier": 2,
                            "tierPreview": {
                                "profileId": "codex-provider-profile",
                                "profileVersion": 41,
                                "model": "codex-implement-current",
                                "effort": "high",
                            },
                        },
                    },
                },
            },
        )

    assert response.status_code == 201
    initial_parameters = mock_service.create_execution.await_args.kwargs[
        "initial_parameters"
    ]
    assert initial_parameters["model"] == "codex-implement-current"
    assert initial_parameters["effort"] == "high"
    assert initial_parameters["modelSource"] == "requested_tier"
    assert initial_parameters["tierPreview"] == {
        "profileId": "codex-provider-profile",
        "profileVersion": 41,
        "model": "codex-implement-current",
        "effort": "high",
    }
    assert initial_parameters["modelTierResolution"] == {
        "requestedModelTier": 2,
        "effectiveModelTier": 2,
        "tierLabel": "Implement",
        "fallbackReason": None,
        "resolvedModel": "codex-implement-current",
        "resolvedEffort": "high",
        "modelSource": "requested_tier",
        "effortSource": "requested_tier",
        "effortApplicationStatus": "unknown",
        "previewMismatch": True,
        "providerProfileId": "codex-provider-profile",
    }
    app.dependency_overrides.clear()


def test_create_task_shaped_execution_defers_selector_preview_comparison() -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    mock_service.create_execution.return_value = _build_execution_record()
    app.dependency_overrides[_get_service] = lambda: mock_service
    default_profile = SimpleNamespace(
        profile_id="codex-default",
        profile_version=11,
        runtime_id="codex_cli",
        provider_id="openrouter",
        default_model_tier=1,
        model_tiers=[
            {
                "label": "Default",
                "model": "default-model",
                "effort": "medium",
            }
        ],
    )
    scalar_result = SimpleNamespace(first=lambda: default_profile)
    app.dependency_overrides[get_async_session] = lambda: SimpleNamespace(
        execute=AsyncMock(
            return_value=SimpleNamespace(scalars=lambda: scalar_result)
        )
    )
    _override_temporal_client(app)
    _override_user_dependencies(app, is_superuser=False)

    with TestClient(app) as test_client:
        response = test_client.post(
            "/api/executions",
            json={
                "type": "workflow",
                "payload": {
                    "repository": "MoonLadderStudios/MoonMind",
                    "targetRuntime": "codex",
                    "workflow": {
                        "instructions": "Use the selector-owned tier preview.",
                        "runtime": {
                            "mode": "codex",
                            "profileSelector": {"providerId": "openai"},
                            "modelTier": 1,
                            "tierPreview": {
                                "profileId": "codex-openai",
                                "profileVersion": 17,
                                "model": "selected-model",
                                "effort": "high",
                            },
                        },
                    },
                },
            },
        )

    assert response.status_code == 201
    initial_parameters = mock_service.create_execution.await_args.kwargs[
        "initial_parameters"
    ]
    assert initial_parameters["modelTierResolution"]["providerProfileId"] == (
        "codex-default"
    )
    assert initial_parameters["modelTierResolution"]["previewMismatch"] is False
    app.dependency_overrides.clear()


@pytest.mark.parametrize("requested_tier", [2, 3])
def test_4636_create_execution_rejects_new_strict_selection(
    requested_tier: int,
) -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    mock_service.create_execution.return_value = _build_execution_record()
    app.dependency_overrides[_get_service] = lambda: mock_service
    app.dependency_overrides[get_async_session] = lambda: SimpleNamespace(
        get=AsyncMock(
            return_value=SimpleNamespace(
                profile_id="codex-provider-profile",
                runtime_id="codex_cli",
                default_model=None,
                default_effort=None,
                model_tiers=[
                    {"label": "Review", "model": "gpt-5-mini", "effort": "low"},
                    {"label": "Implement", "model": "gpt-5.5", "effort": "high"},
                ],
                default_model_tier=1,
            )
        )
    )
    _override_temporal_client(app)
    _override_user_dependencies(app, is_superuser=False)

    with TestClient(app) as test_client:
        response = test_client.post(
            "/api/executions",
            json={
                "type": "workflow",
                "payload": {
                    "repository": "MoonLadderStudios/MoonMind",
                    "targetRuntime": "codex",
                    "workflow": {
                        "instructions": "Implement MM-1170.",
                        "runtime": {
                            "mode": "codex",
                            "providerProfile": "codex-provider-profile",
                            "modelTier": requested_tier,
                            "tierFallback": "strict",
                        },
                    },
                },
            },
        )

    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["code"] == "invalid_execution_request"
    assert "new strict selections are no longer supported" in detail["message"]
    assert "Choose a configured tier or Custom" in detail["message"]
    mock_service.create_execution.assert_not_awaited()
    app.dependency_overrides.clear()


# MoonLadderStudios/MoonMind#3795 — strict tier admission must stop before the
# durable workflow-start and Provider Profile slot-leasing authority boundaries.
@pytest.mark.asyncio
async def test_strict_unavailable_tier_consumes_no_resources_and_default_clamps(
    tmp_path,
) -> None:
    original_backend = settings.workflow.temporal_artifact_backend
    original_root = settings.workflow.temporal_artifact_root
    settings.workflow.temporal_artifact_backend = "local_fs"
    settings.workflow.temporal_artifact_root = str(tmp_path / "artifacts")
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path}/mm3795_strict_tier.db",
        future=True,
    )
    session_factory = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    try:
        async with session_factory() as session:
            session.add(
                ManagedAgentProviderProfile(
                    profile_id="codex-provider-profile",
                    runtime_id="codex_cli",
                    provider_id="openai",
                    enabled=True,
                    auth_state=ProviderProfileAuthState.CONNECTED,
                    model_tiers=[
                        {
                            "label": "Review",
                            "model": "gpt-5-mini",
                            "effort": "low",
                            "parameters": {},
                            "annotations": {},
                        },
                        {
                            "label": "Implement",
                            "model": "gpt-5.5",
                            "effort": "high",
                            "parameters": {},
                            "annotations": {},
                        },
                    ],
                    default_model_tier=1,
                )
            )
            await session.commit()
            service = TemporalExecutionService(session)
            service._client_adapter.start_workflow = AsyncMock(
                return_value=SimpleNamespace(run_id="run-mm3795-clamp")
            )
            user = OperatorAdmission(via="strict-tier-fixture")
            request_payload = {
                "type": "workflow",
                "payload": {
                    "repository": "MoonLadderStudios/MoonMind",
                    "targetRuntime": "codex",
                    "workflow": {
                        "instructions": "Implement MoonLadderStudios/MoonMind#3795.",
                        "runtime": {
                            "mode": "codex",
                            "providerProfile": "codex-provider-profile",
                            "modelTier": 3,
                            "tierFallback": "strict",
                        },
                    },
                },
            }

            with pytest.raises(HTTPException) as exc_info:
                await executions_module._create_execution_from_workflow_request(
                    request=CreateJobRequest.model_validate(request_payload),
                    service=service,
                    user=user,
                    session=session,
                    principal_context={},
                    access=ArtifactAccessContext.for_operator(user),
                )

            assert exc_info.value.status_code == 422
            service._client_adapter.start_workflow.assert_not_awaited()
            execution_rows = (
                await session.execute(select(TemporalExecutionCanonicalRecord))
            ).scalars().all()
            slot_leases = (
                await session.execute(select(ProviderProfileSlotLease))
            ).scalars().all()
            assert execution_rows == []
            assert slot_leases == []

            del request_payload["payload"]["workflow"]["runtime"]["tierFallback"]
            clamped = await executions_module._create_execution_from_workflow_request(
                request=CreateJobRequest.model_validate(request_payload),
                service=service,
                user=user,
                session=session,
                principal_context={},
                access=ArtifactAccessContext.for_operator(user),
            )

            assert clamped.model == "gpt-5.5"
            assert clamped.input_parameters["modelTierResolution"] == {
                "requestedModelTier": 3,
                "effectiveModelTier": 2,
                "tierLabel": "Implement",
                "fallbackReason": "requested_tier_above_configured_range",
                "resolvedModel": "gpt-5.5",
                "resolvedEffort": "high",
                "modelSource": "requested_tier",
                "effortSource": "requested_tier",
                "effortApplicationStatus": "unknown",
                "previewMismatch": False,
                "providerProfileId": "codex-provider-profile",
            }
            service._client_adapter.start_workflow.assert_awaited_once()

            # MoonLadderStudios/MoonMind#3800 — launch-time history remains
            # authoritative after the selected Provider Profile changes.
            source_record = await session.get(
                TemporalExecutionCanonicalRecord,
                clamped.workflow_id,
            )
            assert source_record is not None
            source_record.state = MoonMindWorkflowState.COMPLETED
            source_record.close_status = TemporalExecutionCloseStatus.COMPLETED
            source_record.closed_at = datetime.now(UTC)
            profile = await session.get(
                ManagedAgentProviderProfile,
                "codex-provider-profile",
            )
            assert profile is not None
            profile.model_tiers = [
                {
                    "label": "Edited after launch",
                    "model": "gpt-5-mini-edited",
                    "effort": "low",
                    "parameters": {},
                    "annotations": {},
                }
            ]
            profile.default_model_tier = 1
            await session.commit()
            await session.refresh(source_record)

            service._client_adapter.describe_workflow = AsyncMock(
                side_effect=RuntimeError("Temporal history is unavailable in unit test")
            )
            historical_record = await service.describe_execution(
                clamped.workflow_id
            )
            historical = _serialize_execution(historical_record, user=user)

            assert historical.status == "completed"
            assert historical.model == "gpt-5.5"
            assert historical.effort == "high"
            assert historical.input_parameters["modelTierResolution"] == {
                "requestedModelTier": 3,
                "effectiveModelTier": 2,
                "tierLabel": "Implement",
                "fallbackReason": "requested_tier_above_configured_range",
                "resolvedModel": "gpt-5.5",
                "resolvedEffort": "high",
                "modelSource": "requested_tier",
                "effortSource": "requested_tier",
                "effortApplicationStatus": "unknown",
                "previewMismatch": False,
                "providerProfileId": "codex-provider-profile",
            }
    finally:
        await engine.dispose()
        settings.workflow.temporal_artifact_backend = original_backend
        settings.workflow.temporal_artifact_root = original_root


def test_create_task_shaped_execution_preserves_task_title_and_publish_overrides(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "workflow": {
                    "title": "Fix login redirect",
                    "instructions": "Update OAuth callback behavior.",
                    "publish": {
                        "mode": "pr",
                        "prTitle": "PR: Ensure OAuth redirect is correct",
                        "prBody": "Adds integration tests and updates callback routing.",
                    },
                },
            },
        },
    )

    assert response.status_code == 201
    called_kwargs = service.create_execution.await_args.kwargs
    initial_parameters = called_kwargs["initial_parameters"]

    assert initial_parameters["workflow"]["title"] == "Fix login redirect"
    assert initial_parameters["workflow"]["publish"]["prTitle"] == "PR: Ensure OAuth redirect is correct"
    assert initial_parameters["workflow"]["publish"]["prBody"] == "Adds integration tests and updates callback routing."

def test_create_task_shaped_execution_preserves_merge_automation_request(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "repository": "MoonLadderStudios/MoonMind",
                "targetRuntime": "codex_cli",
                "publishMode": "pr",
                "mergeAutomation": {
                    "enabled": True,
                    "mergeMethod": "squash",
                    "fallbackPollSeconds": 60,
                },
                "workflow": {
                    "instructions": "Implement and publish a pull request.",
                    "runtime": {"mode": "codex_cli"},
                    "publish": {"mode": "pr"},
                },
            },
        },
    )

    assert response.status_code == 201
    initial_parameters = service.create_execution.await_args.kwargs[
        "initial_parameters"
    ]
    assert initial_parameters["publishMode"] == "pr"
    assert initial_parameters["workflow"]["publish"]["mode"] == "pr"
    assert initial_parameters["mergeAutomation"] == {
        "enabled": True,
        "mergeMethod": "squash",
        "fallbackPollSeconds": 60,
    }

def test_create_task_shaped_execution_preserves_nested_merge_automation_request(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "repository": "MoonLadderStudios/MoonMind",
                "targetRuntime": "codex_cli",
                "workflow": {
                    "instructions": "Implement and publish a pull request.",
                    "runtime": {"mode": "codex_cli"},
                    "publish": {
                        "mode": "pr",
                        "mergeAutomation": {
                            "enabled": True,
                            "mergeMethod": "rebase",
                        },
                    },
                    "mergeAutomation": {
                        "enabled": True,
                        "automatedReview": "optional",
                    },
                },
            },
        },
    )

    assert response.status_code == 201
    initial_parameters = service.create_execution.await_args.kwargs[
        "initial_parameters"
    ]
    assert initial_parameters["workflow"]["mergeAutomation"] == {
        "enabled": True,
        "automatedReview": "optional",
    }
    assert initial_parameters["workflow"]["publish"]["mergeAutomation"] == {
        "enabled": True,
        "mergeMethod": "rebase",
    }

def test_serialize_execution_exposes_merge_automation_as_publish_mode() -> None:
    record = _build_execution_record()
    record.parameters = {
        "publishMode": "pr",
        "workflow": {
            "publish": {
                "mode": "pr",
                "mergeAutomation": {"enabled": True},
            },
        },
    }

    payload = _serialize_execution(record)

    assert payload.publish_mode == "pr_with_merge_automation"
    assert "mergeAutomationSelected" not in payload.model_dump(by_alias=True)


def test_serialize_execution_projects_observability_from_finish_summary() -> None:
    record = _build_execution_record(state=MoonMindWorkflowState.COMPLETED)
    record.close_status = TemporalExecutionCloseStatus.COMPLETED
    record.memo["worker_id"] = "worker-7"
    record.memo["finishSummary"] = {
        "timestamps": {"durationMs": 12345},
        "finishOutcome": {"code": "NO_CHANGES", "reason": "No local changes"},
        "runQuality": {
            "code": "flaky_test_detected",
            "reason": "A flaky test was retried before passing.",
            "tags": ["flaky_test", "retry"],
            "severity": "high",
        },
        "cost": {"status": "not_recorded", "amountUsd": None},
    }

    payload = _serialize_execution(record).model_dump(by_alias=True)

    assert payload["runMetrics"] == {
        "durationMs": 12345,
        "outcomeCode": "NO_COMMIT",
        "success": True,
        "successRateSample": {"success": 1, "sampleSize": 1},
        "cost": {"status": "not_recorded", "amountUsd": None},
    }
    assert payload["improvementSignals"][0]["tags"] == ["flaky_test", "retry"]
    assert payload["recommendedNextAction"] == (
        "No follow-up required unless the outcome is unexpected."
    )
    assert payload["logContext"] == {
        "workflowId": "mm:wf-1",
        "runId": "run-2",
        "workerId": "worker-7",
        "namespace": "moonmind",
    }


@pytest.mark.parametrize(
    ("state", "close_status"),
    [
        (MoonMindWorkflowState.COMPLETED, TemporalExecutionCloseStatus.COMPLETED),
        (MoonMindWorkflowState.COMPLETED, None),
        (MoonMindWorkflowState.EXECUTING, TemporalExecutionCloseStatus.COMPLETED),
    ],
)
def test_serialize_completed_idle_execution_recommends_review_without_finish_summary(
    state: MoonMindWorkflowState,
    close_status: TemporalExecutionCloseStatus | None,
) -> None:
    record = _build_execution_record(state=state)
    record.close_status = close_status
    record.memo.update(
        objectiveOutcome="idle",
        summary="Search deferred: provider capacity is occupied. No issue was claimed.",
    )

    payload = _serialize_execution(record).model_dump(by_alias=True)

    assert payload["finishSummary"] is None
    assert payload["recommendedNextAction"] == "Review the completed execution summary."
    assert payload["memo"]["objectiveOutcome"] == "idle"
    assert payload["summary"] == record.memo["summary"]
    assert payload["runMetrics"]["success"] is None
    assert payload["runMetrics"]["successRateSample"] == {
        "success": 0,
        "sampleSize": 0,
    }


def test_serialize_execution_omits_success_rate_sample_for_active_run() -> None:
    record = _build_execution_record(state=MoonMindWorkflowState.EXECUTING)

    payload = _serialize_execution(record).model_dump(by_alias=True)

    assert payload["runMetrics"]["success"] is False
    assert payload["runMetrics"]["successRateSample"] == {
        "success": 0,
        "sampleSize": 0,
    }
    assert payload["recommendedNextAction"] == (
        "Monitor execution until a terminal outcome is available."
    )


@pytest.mark.parametrize(
    "serializer", [_serialize_execution, _serialize_execution_list_item]
)
@pytest.mark.parametrize(
    "outcome, expected",
    [
        ("active", "active"),
        ("succeeded", "succeeded"),
        ("failed", "failed"),
        ("cancelled", "cancelled"),
        ("idle", "idle"),
        ("verification_blocked", "verification_blocked"),
        (None, None),
        ("unknown", "unknown"),
        ("unrecognized_outcome", None),
        ({"outcome": "idle"}, None),
    ],
)
def test_execution_projection_exposes_bounded_objective_outcome(
    serializer, outcome, expected
) -> None:
    record = _build_execution_record(state=MoonMindWorkflowState.COMPLETED)
    record.close_status = TemporalExecutionCloseStatus.COMPLETED
    record.memo["objectiveOutcome"] = outcome

    payload = serializer(record).model_dump(by_alias=True, mode="json")

    assert payload["objectiveOutcome"] == expected
    assert payload["state"] == "completed"
    assert payload["rawState"] == "completed"
    assert payload["temporalStatus"] == "completed"
    assert payload["closeStatus"] == "completed"
    assert record.memo["objectiveOutcome"] == outcome
    if serializer is _serialize_execution:
        assert payload["memo"]["objectiveOutcome"] == outcome
    else:
        assert "memo" not in payload


@pytest.mark.parametrize(
    "serializer", [_serialize_execution, _serialize_execution_list_item]
)
@pytest.mark.parametrize("summary_source", ["record", "memo"])
@pytest.mark.parametrize(
    "stored_outcome, final_outcome",
    [
        ("active", "failed"),
        (None, "verification_blocked"),
        ("active", "idle"),
        ("active", "cancelled"),
        ("active", "succeeded"),
    ],
)
def test_terminal_execution_projection_recovers_objective_from_finish_summary(
    serializer, summary_source, stored_outcome, final_outcome
) -> None:
    record = _build_execution_record(state=MoonMindWorkflowState.COMPLETED)
    record.close_status = TemporalExecutionCloseStatus.COMPLETED
    record.memo["objectiveOutcome"] = stored_outcome
    finish_summary = {
        "finishOutcome": {"code": "PUBLISHED_PR"},
        "publishContext": {"objectiveOutcome": final_outcome},
    }
    if summary_source == "record":
        record.finish_summary_json = finish_summary
    else:
        record.memo["finishSummary"] = finish_summary

    payload = serializer(record).model_dump(by_alias=True, mode="json")

    assert payload["objectiveOutcome"] == final_outcome
    assert payload["state"] == "completed"
    assert payload["closeStatus"] == "completed"
    assert record.memo["objectiveOutcome"] == stored_outcome
    if serializer is _serialize_execution:
        expected_success = (
            None if final_outcome == "idle" else final_outcome == "succeeded"
        )
        assert payload["runMetrics"]["success"] is expected_success


@pytest.mark.parametrize(
    "serializer", [_serialize_execution, _serialize_execution_list_item]
)
@pytest.mark.parametrize(
    "state, stored_outcome, summary_outcome, expected",
    [
        (MoonMindWorkflowState.COMPLETED, "failed", "succeeded", "failed"),
        (MoonMindWorkflowState.COMPLETED, "succeeded", "failed", "succeeded"),
        (MoonMindWorkflowState.COMPLETED, "active", "active", "active"),
        (MoonMindWorkflowState.COMPLETED, "active", "unknown", "active"),
        (MoonMindWorkflowState.COMPLETED, None, {"outcome": "failed"}, None),
        (MoonMindWorkflowState.EXECUTING, "active", "failed", "active"),
        (MoonMindWorkflowState.NO_COMMIT, "succeeded", "failed", "succeeded"),
    ],
)
def test_finish_summary_does_not_override_settled_or_active_objective(
    serializer, state, stored_outcome, summary_outcome, expected
) -> None:
    record = _build_execution_record(state=state)
    record.memo["objectiveOutcome"] = stored_outcome
    record.finish_summary_json = {
        "publishContext": {"objectiveOutcome": summary_outcome}
    }

    assert serializer(record).objective_outcome == expected


@pytest.mark.parametrize(
    "state, close_status, outcome, success, sample_size",
    [
        (MoonMindWorkflowState.COMPLETED, TemporalExecutionCloseStatus.COMPLETED, "idle", None, 0),
        (MoonMindWorkflowState.COMPLETED, None, "idle", None, 0),
        (MoonMindWorkflowState.COMPLETED, TemporalExecutionCloseStatus.COMPLETED, "succeeded", True, 1),
        (MoonMindWorkflowState.COMPLETED, TemporalExecutionCloseStatus.COMPLETED, "failed", False, 1),
        (MoonMindWorkflowState.COMPLETED, TemporalExecutionCloseStatus.COMPLETED, "verification_blocked", False, 1),
        (MoonMindWorkflowState.COMPLETED, TemporalExecutionCloseStatus.COMPLETED, "cancelled", False, 1),
        (MoonMindWorkflowState.NO_COMMIT, TemporalExecutionCloseStatus.COMPLETED, "succeeded", True, 1),
        (MoonMindWorkflowState.NO_COMMIT, TemporalExecutionCloseStatus.COMPLETED, "active", True, 1),
        (MoonMindWorkflowState.NO_COMMIT, TemporalExecutionCloseStatus.COMPLETED, "idle", True, 1),
        (MoonMindWorkflowState.NO_COMMIT, None, "succeeded", True, 1),
        (MoonMindWorkflowState.FAILED, TemporalExecutionCloseStatus.FAILED, "failed", False, 1),
        (MoonMindWorkflowState.FAILED, TemporalExecutionCloseStatus.FAILED, "idle", False, 1),
        (MoonMindWorkflowState.FAILED, TemporalExecutionCloseStatus.COMPLETED, "idle", False, 1),
        (MoonMindWorkflowState.CANCELED, TemporalExecutionCloseStatus.CANCELED, "idle", False, 1),
        (MoonMindWorkflowState.CANCELED, TemporalExecutionCloseStatus.COMPLETED, "idle", False, 1),
        (MoonMindWorkflowState.EXECUTING, None, "active", False, 0),
        (MoonMindWorkflowState.EXECUTING, None, "idle", False, 0),
        (MoonMindWorkflowState.EXECUTING, TemporalExecutionCloseStatus.COMPLETED, "idle", None, 0),
        (MoonMindWorkflowState.AWAITING_SLOT, None, "active", False, 0),
        (MoonMindWorkflowState.AWAITING_SLOT, TemporalExecutionCloseStatus.COMPLETED, "idle", None, 0),
    ],
)
def test_execution_metrics_exclude_idle_without_hiding_terminal_outcomes(
    state, close_status, outcome, success, sample_size
) -> None:
    record = _build_execution_record(state=state)
    record.close_status = close_status
    record.memo["objectiveOutcome"] = outcome
    record.memo["summary"] = "Search deferred: no provider capacity; no issue was claimed."

    payload = _serialize_execution(record).model_dump(by_alias=True, mode="json")

    assert payload["runMetrics"]["success"] is success
    assert payload["runMetrics"]["successRateSample"] == {
        "success": 1 if success else 0,
        "sampleSize": sample_size,
    }
    assert payload["state"] == state.value
    assert payload["rawState"] == state.value
    assert payload["closeStatus"] == (close_status.value if close_status else None)
    assert payload["memo"]["summary"] == record.memo["summary"]


def test_serialize_execution_handles_mixed_timezone_duration_inputs() -> None:
    record = _build_execution_record(state=MoonMindWorkflowState.FAILED)
    record.close_status = TemporalExecutionCloseStatus.FAILED
    record.started_at = datetime(2026, 6, 4, 12, 0, tzinfo=UTC)
    record.updated_at = datetime(2026, 6, 4, 12, 1)

    payload = _serialize_execution(record).model_dump(by_alias=True)

    assert payload["runMetrics"]["durationMs"] is None
    assert payload["runMetrics"]["successRateSample"] == {
        "success": 0,
        "sampleSize": 1,
    }


def test_serialize_execution_exposes_snake_case_publish_merge_automation_as_publish_mode() -> None:
    record = _build_execution_record()
    record.parameters = {
        "publishMode": "pr",
        "publish": {
            "mode": "pr",
            "merge_automation": {"enabled": True},
        },
    }

    payload = _serialize_execution(record)

    assert payload.publish_mode == "pr_with_merge_automation"
    assert "mergeAutomationSelected" not in payload.model_dump(by_alias=True)

def test_serialize_execution_keeps_plain_pr_publish_mode_without_merge_automation() -> None:
    record = _build_execution_record()
    record.parameters = {"publishMode": "pr", "mergeAutomation": {"enabled": False}}

    payload = _serialize_execution(record)

    assert payload.publish_mode == "pr"
    assert "mergeAutomationSelected" not in payload.model_dump(by_alias=True)

def test_create_task_shaped_execution_preserves_story_output_contract(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "workflow": {
                    "title": "Break down task proposal design",
                    "instructions": "Extract stories from docs/Steps/StepExecutionsAndCheckpointing.md.",
                    "storyOutput": {
                        "mode": "jira",
                        "jira": {
                            "projectKey": "MM",
                            "issueTypeId": "10001",
                            "issueTypeName": "Story",
                            "dependencyMode": "linear_blocker_chain",
                            "labels": ["moonmind"],
                        },
                    },
                },
            },
        },
    )

    assert response.status_code == 201
    initial_parameters = service.create_execution.await_args.kwargs["initial_parameters"]
    assert initial_parameters["storyOutput"] == {
        "mode": "jira",
        "jira": {
            "projectKey": "MM",
            "issueTypeId": "10001",
            "issueTypeName": "Story",
            "dependencyMode": "linear_blocker_chain",
            "labels": ["moonmind"],
        },
    }
    assert initial_parameters["workflow"]["storyOutput"] == initial_parameters["storyOutput"]

def test_create_task_shaped_execution_defaults_partial_story_output_mode(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "workflow": {
                    "title": "Break down task proposal design",
                    "instructions": "Extract stories from docs/Steps/StepExecutionsAndCheckpointing.md.",
                    "storyOutput": {
                        "jira": {
                            "projectKey": "MM",
                            "issueTypeId": "10001",
                        },
                    },
                },
            },
        },
    )

    assert response.status_code == 201
    initial_parameters = service.create_execution.await_args.kwargs["initial_parameters"]
    assert initial_parameters["storyOutput"] == {
        "mode": "jira",
        "jira": {
            "projectKey": "MM",
            "issueTypeId": "10001",
        },
    }

def test_create_task_shaped_execution_defaults_runtime_into_parameters(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()
    monkeypatch.setattr(settings.workflow, "default_runtime", "codex_cli")

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "repository": "MoonLadderStudios/MoonMind",
                "workflow": {
                    "title": "Resolve queued PR",
                    "instructions": "Run pr-resolver for the branch.",
                },
            },
        },
    )

    assert response.status_code == 201
    initial_parameters = service.create_execution.await_args.kwargs[
        "initial_parameters"
    ]
    assert initial_parameters["targetRuntime"] == "codex_cli"
    assert initial_parameters["workflow"]["runtime"]["mode"] == "codex_cli"


@pytest.mark.parametrize(
    "model,effort,invalid_field",
    [
        ("chosen-model", "high", None),
        (None, None, None),
        (42, "high", "model"),
        ("chosen-model", True, "effort"),
    ],
)
def test_create_task_shaped_execution_validates_selection_and_normalizes_step_metadata(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
    model: str | int | None,
    effort: str | bool | None,
    invalid_field: str | None,
) -> None:
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()
    test_client.app.dependency_overrides[get_async_session] = lambda: None

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "repository": "MoonLadderStudios/MoonMind",
                "targetRuntime": "codex_cli",
                "workflow": {
                    "title": "Preserve scalar runtime fields",
                    "instructions": "Normalize step runtime metadata.",
                    "steps": [
                        {
                            "id": "scalar-runtime",
                            "instructions": "Use a step profile.",
                            "runtime": {
                                "mode": "CLAUDE",
                                "model": model,
                                "effort": effort,
                                "profileId": 123,
                            },
                        }
                    ],
                },
            },
        },
    )

    if invalid_field is not None:
        assert response.status_code == 422, response.json()
        assert (
            f"{invalid_field} must be a string or null"
            in response.json()["detail"]["message"]
        )
        service.create_execution.assert_not_awaited()
        return

    assert response.status_code == 201, response.json()
    initial_parameters = service.create_execution.await_args.kwargs[
        "initial_parameters"
    ]
    runtime = initial_parameters["workflow"]["steps"][0]["runtime"]
    assert runtime["mode"] == "claude_code"
    assert runtime["model"] == model
    assert runtime["effort"] == effort
    if model is not None:
        assert runtime["requestedModel"] == model
        assert runtime["modelSource"] == "task_override"
    else:
        assert "requestedModel" not in runtime
        assert runtime["modelSource"] in {"runtime_default", "none"}
    assert runtime["profileId"] == "123"
    assert runtime["providerProfile"] == "123"


def test_mm1171_create_execution_preserves_runtime_tier_intent(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()
    test_client.app.dependency_overrides[get_async_session] = lambda: None

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "repository": "MoonLadderStudios/MoonMind",
                "targetRuntime": "codex_cli",
                "workflow": {
                    "title": "Preserve MM-1168 tier intent",
                    "instructions": "Run a portable tiered workflow.",
                    "runtime": {
                        "providerProfileRef": "codex-openai",
                        "profileSelector": {"providerId": "openai"},
                        "modelTier": 2,
                        "tierPreview": {
                            "profileId": "codex-openai",
                            "profileVersion": 17,
                            "model": "gpt-5.5",
                            "effort": "high",
                        },
                    },
                    "steps": [
                        {
                            "id": "implement",
                            "instructions": "Implement.",
                            "runtime": {
                                "providerProfileRef": "codex-openai",
                                "profileSelector": {"providerId": "openai"},
                                "modelTier": 3,
                                "tierPreview": {
                                    "profileId": "codex-openai",
                                    "profileVersion": 17,
                                    "model": "gpt-5.5",
                                    "effort": "xhigh",
                                },
                            },
                        }
                    ],
                },
            },
        },
    )

    assert response.status_code == 201, response.json()
    initial_parameters = service.create_execution.await_args.kwargs[
        "initial_parameters"
    ]
    assert initial_parameters["profileSelector"] == {"providerId": "openai"}
    assert initial_parameters["runtime"]["profileSelector"] == {"providerId": "openai"}
    workflow_runtime = initial_parameters["workflow"]["runtime"]
    assert workflow_runtime["providerProfileRef"] == "codex-openai"
    assert workflow_runtime["profileSelector"] == {"providerId": "openai"}
    assert workflow_runtime["modelTier"] == 2
    assert "tierFallback" not in workflow_runtime
    assert workflow_runtime["tierPreview"] == {
        "profileId": "codex-openai",
        "profileVersion": 17,
        "model": "gpt-5.5",
        "effort": "high",
    }
    assert initial_parameters["tierPreview"] == workflow_runtime["tierPreview"]
    assert "requestedModel" not in workflow_runtime
    assert "model" not in workflow_runtime

    step_runtime = initial_parameters["workflow"]["steps"][0]["runtime"]
    assert step_runtime["providerProfileRef"] == "codex-openai"
    assert step_runtime["profileSelector"] == {"providerId": "openai"}
    assert step_runtime["modelTier"] == 3
    assert "tierFallback" not in step_runtime
    assert step_runtime["tierPreview"] == {
        "profileId": "codex-openai",
        "profileVersion": 17,
        "model": "gpt-5.5",
        "effort": "xhigh",
    }
    assert "requestedModel" not in step_runtime


def test_mm1171_create_execution_rejects_invalid_runtime_tier_intent(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()
    test_client.app.dependency_overrides[get_async_session] = lambda: None

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "repository": "MoonLadderStudios/MoonMind",
                "targetRuntime": "codex_cli",
                "workflow": {
                    "title": "Reject bad tier",
                    "instructions": "Run a workflow.",
                    "runtime": {"modelTier": "2"},
                },
            },
        },
    )

    assert response.status_code == 422
    assert "modelTier" in response.json()["detail"]["message"]

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "repository": "MoonLadderStudios/MoonMind",
                "targetRuntime": "codex_cli",
                "workflow": {
                    "title": "Reject bad fallback",
                    "instructions": "Run a workflow.",
                    "steps": [
                        {
                            "id": "verify",
                            "instructions": "Verify.",
                            "runtime": {"modelTier": 1, "tierFallback": "soft"},
                        }
                    ],
                },
            },
        },
    )

    assert response.status_code == 422
    assert "tierFallback" in response.json()["detail"]["message"]

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "repository": "MoonLadderStudios/MoonMind",
                "targetRuntime": "codex_cli",
                "workflow": {
                    "title": "Reject bad hard override audit",
                    "instructions": "Run a workflow.",
                    "runtime": {
                        "modelTier": 1,
                        "model": "gpt-x",
                        "hardOverrideAudit": "yes",
                    },
                },
            },
        },
    )

    assert response.status_code == 422
    assert "hardOverrideAudit" in response.json()["detail"]["message"]

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "repository": "MoonLadderStudios/MoonMind",
                "targetRuntime": "codex_cli",
                "workflow": {
                    "title": "Reject malformed preview",
                    "instructions": "Run a workflow.",
                    "runtime": {
                        "modelTier": 1,
                        "tierPreview": {
                            "profileId": "codex-default",
                            "profileVersion": {"revision": 1},
                            "model": "gpt-5.5",
                            "effort": "high",
                        },
                    },
                },
            },
        },
    )

    assert response.status_code == 422
    assert "tierPreview.profileVersion" in response.json()["detail"]["message"]


def test_mm1171_create_execution_rejects_below_range_runtime_tier_intent(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()
    test_client.app.dependency_overrides[get_async_session] = lambda: None

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "repository": "MoonLadderStudios/MoonMind",
                "targetRuntime": "codex_cli",
                "workflow": {
                    "title": "Reject below-range tier",
                    "instructions": "Run a workflow.",
                    "runtime": {"modelTier": 0},
                },
            },
        },
    )

    assert response.status_code == 422
    assert "greater than or equal to 1" in response.json()["detail"]["message"]


def test_create_task_shaped_execution_preserves_preset_schedule_provenance(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "repository": "MoonLadderStudios/MoonMind",
                "targetRuntime": "codex_cli",
                "workflow": {
                    "title": "MM-747 goal",
                    "instructions": "Complete Jira issue MM-747.",
                    "steps": [
                        {
                            "id": "step-1",
                            "title": "Implement",
                            "instructions": "Implement MM-747.",
                        }
                    ],
                    "taskTemplate": {
                        "slug": "jira-implement",
                        "scope": "global",
                    },
                    "presetSchedule": {
                        "source": "goal",
                        "reason": "jira_issue_goal",
                        "presetSlug": "jira-implement",
                        "presetDigest": "digest-1",
                        "jiraIssueKey": "MM-747",
                    },
                    "appliedStepTemplates": [
                        {
                            "slug": "jira-implement",
                            "stepIds": ["step-1"],
                        }
                    ],
                },
            },
        },
    )

    assert response.status_code == 201
    initial_parameters = service.create_execution.await_args.kwargs[
        "initial_parameters"
    ]
    task = initial_parameters["workflow"]
    assert task["taskTemplate"] == {
        "slug": "jira-implement",
        "scope": "global",
    }
    assert task["presetSchedule"] == {
        "source": "goal",
        "reason": "jira_issue_goal",
        "presetSlug": "jira-implement",
        "presetDigest": "digest-1",
        "jiraIssueKey": "MM-747",
    }
    assert task["appliedStepTemplates"][0]["slug"] == "jira-implement"


def test_create_task_shaped_execution_preserves_steps_and_uses_step_title_defaults(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "repository": "MoonLadderStudios/MoonMind",
                "workflow": {
                    "runtime": {
                        "mode": "claude_code",
                    },
                    "steps": [
                        {
                            "id": "tpl:demo:1:01",
                            "title": "Clarify the create-task recovery plan",
                            "instructions": "Audit the regression and list the missing controls.",
                            "skill": {
                                "id": "speckit-clarify",
                                "args": {"feature": "workflow-start"},
                                "requiredCapabilities": ["git", "github"],
                            },
                        },
                        {
                            "id": "tpl:demo:1:02",
                            "title": "Implement the restored builder",
                            "instructions": "Restore presets and multi-step submission.",
                            "runtime": {
                                "mode": "codex_cli",
                                "model": "gpt-5.4",
                                "effort": "high",
                            },
                        },
                    ],
                },
            },
        },
    )

    assert response.status_code == 201
    called_kwargs = service.create_execution.await_args.kwargs
    initial_parameters = called_kwargs["initial_parameters"]

    assert called_kwargs["title"] == "Clarify the create-task recovery plan"
    assert (
        called_kwargs["summary"]
        == "Audit the regression and list the missing controls."
    )
    assert initial_parameters["stepCount"] == 2
    assert initial_parameters["workflow"]["steps"] == [
        {
            "id": "tpl:demo:1:01",
            "title": "Clarify the create-task recovery plan",
            "instructions": "Audit the regression and list the missing controls.",
            "skill": {
                "id": "speckit-clarify",
                "inputs": {"feature": "workflow-start"},
                "requiredCapabilities": ["git", "github"],
            },
        },
        {
            "id": "tpl:demo:1:02",
            "title": "Implement the restored builder",
            "instructions": "Restore presets and multi-step submission.",
            "runtime": {
                "mode": "codex_cli",
                "model": "gpt-5.4",
                "effort": "high",
                "resolvedModel": "gpt-5.4",
                "resolvedEffort": "high",
                "requestedModel": "gpt-5.4",
                "modelSource": "task_override",
            },
        },
    ]

def test_create_task_shaped_execution_preserves_recursive_preset_metadata(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "repository": "MoonLadderStudios/MoonMind",
                "workflow": {
                    "title": "Compile recursive presets",
                    "instructions": "Run the compiled task.",
                    "runtime": {"mode": "codex_cli"},
                    "publish": {"mode": "pr"},
                    "jira": {"issueKey": "MM-630"},
                    "authoredPresets": [
                        {
                            "presetSlug": "root-preset",
                            "presetDigest": "digest-1",
                            "includePath": ["root-preset"],
                        },
                        {
                            "presetSlug": "child-preset",
                            "presetDigest": "digest-1",
                            "alias": "checks",
                            "inputMapping": {"target": "recursive presets"},
                            "includePath": [
                                "root-preset",
                                "checks:child-preset",
                            ],
                        },
                    ],
                    "appliedStepTemplates": [
                        {
                            "slug": "root-preset",
                            "stepIds": [
                                "tpl:root-preset:1:01",
                                "tpl:child-preset:1:01",
                            ],
                            "composition": {
                                "slug": "root-preset",
                                "path": ["root-preset"],
                                "stepIds": [
                                    "tpl:root-preset:1:01",
                                    "tpl:child-preset:1:01",
                                ],
                                "includes": [
                                    {
                                        "slug": "child-preset",
                                        "alias": "checks",
                                        "path": [
                                            "root-preset",
                                            "checks:child-preset",
                                        ],
                                        "stepIds": ["tpl:child-preset:1:01"],
                                    }
                                ],
                            },
                        }
                    ],
                    "steps": [
                        {
                            "id": "tpl:root-preset:1:01",
                            "title": "Prepare task",
                            "instructions": "Prepare the task context.",
                            "source": {
                                "kind": "preset-derived",
                                "presetSlug": "root-preset",
                                "presetDigest": "digest-1",
                                "includePath": ["root-preset"],
                                "originalStepId": "prepare-task",
                            },
                        },
                        {
                            "id": "tpl:child-preset:1:01",
                            "title": "Run checks",
                            "instructions": "Run recursive preset checks.",
                            "source": {
                                "kind": "preset-derived",
                                "presetSlug": "child-preset",
                                "presetDigest": "digest-1",
                                "includePath": [
                                    "root-preset",
                                    "checks:child-preset",
                                ],
                                "originalStepId": "run-checks",
                            },
                        },
                    ],
                },
            },
        },
    )

    assert response.status_code == 201
    task = service.create_execution.await_args.kwargs["initial_parameters"]["workflow"]
    assert task["steps"][0]["source"]["presetSlug"] == "root-preset"
    assert task["steps"][0]["source"]["originalStepId"] == "prepare-task"
    assert task["steps"][1]["source"]["includePath"] == [
        "root-preset",
        "checks:child-preset",
    ]
    assert task["steps"][1]["source"]["originalStepId"] == "run-checks"
    assert [preset["presetSlug"] for preset in task["authoredPresets"]] == [
        "root-preset",
        "child-preset",
    ]
    assert task["authoredPresets"][1]["inputMapping"] == {
        "target": "recursive presets"
    }
    assert task["appliedStepTemplates"][0]["composition"]["includes"][0]["alias"] == (
        "checks"
    )
    assert task["runtime"] == {
        "mode": "codex_cli",
        "providerProfileRef": "test-codex_cli",
    }
    assert task["publish"] == {"mode": "pr"}


def test_create_task_shaped_execution_preserves_manual_and_preset_step_order(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "workflow": {
                    "instructions": "Run mixed task.",
                    "authoredPresets": [
                        {
                            "presetSlug": "parent-flow",
                            "presetDigest": "digest-1",
                            "includePath": ["parent-flow"],
                        }
                    ],
                    "steps": [
                        {
                            "id": "manual-before",
                            "type": "skill",
                            "instructions": "Manual before.",
                            "skill": {"id": "auto"},
                        },
                        {
                            "id": "tpl:parent-flow:1:01:abcdef12",
                            "type": "skill",
                            "instructions": "Preset one.",
                            "skill": {"id": "auto"},
                            "source": {
                                "kind": "preset-derived",
                                "presetSlug": "parent-flow",
                                "presetDigest": "digest-1",
                                "includePath": ["parent-flow"],
                                "originalStepId": "preset-derived-1",
                            },
                        },
                        {
                            "id": "tpl:parent-flow:1:02:abcdef12",
                            "type": "skill",
                            "instructions": "Preset two.",
                            "skill": {"id": "auto"},
                            "source": {
                                "kind": "preset-derived",
                                "presetSlug": "parent-flow",
                                "presetDigest": "digest-1",
                                "includePath": ["parent-flow"],
                                "originalStepId": "preset-derived-2",
                            },
                        },
                        {
                            "id": "manual-after",
                            "type": "skill",
                            "instructions": "Manual after.",
                            "skill": {"id": "auto"},
                        },
                    ],
                },
            },
        },
    )

    assert response.status_code == 201
    task = service.create_execution.await_args.kwargs["initial_parameters"]["workflow"]
    assert [step["id"] for step in task["steps"]] == [
        "manual-before",
        "tpl:parent-flow:1:01:abcdef12",
        "tpl:parent-flow:1:02:abcdef12",
        "manual-after",
    ]
    assert task["steps"][0].get("source") in (None, {"kind": "manual"})
    assert task["steps"][3].get("source") in (None, {"kind": "manual"})
    assert task["steps"][1]["source"]["originalStepId"] == "preset-derived-1"
    assert task["steps"][2]["source"]["originalStepId"] == "preset-derived-2"


def test_create_task_shaped_execution_preserves_detached_edited_step_source(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()

    detached_source = {
        "kind": "detached",
        "presetSlug": "quality-flow",
        "presetDigest": "digest-1",
        "includePath": ["root-flow", "quality-flow"],
        "originalStepId": "lint-target",
    }
    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "workflow": {
                    "instructions": "Run edited preset step.",
                    "steps": [
                        {
                            "id": "edited-lint-step",
                            "type": "skill",
                            "instructions": "Edited lint instructions.",
                            "skill": {"id": "auto"},
                            "source": detached_source,
                        }
                    ],
                },
            },
        },
    )

    assert response.status_code == 201
    task = service.create_execution.await_args.kwargs["initial_parameters"]["workflow"]
    assert task["steps"][0]["instructions"] == "Edited lint instructions."
    assert task["steps"][0]["source"] == detached_source

def test_create_task_shaped_execution_does_not_fabricate_manual_preset_metadata(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "workflow": {
                    "title": "Manual task",
                    "instructions": "Run one manual step.",
                    "steps": [
                        {
                            "id": "manual-1",
                            "title": "Manual step",
                            "instructions": "Do the manual work.",
                        }
                    ],
                },
            },
        },
    )

    assert response.status_code == 201
    task = service.create_execution.await_args.kwargs["initial_parameters"]["workflow"]
    assert "authoredPresets" not in task
    assert "appliedStepTemplates" not in task
    assert "source" not in task["steps"][0]

def test_create_task_shaped_execution_rejects_pr_resolver_without_structured_selector(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "workflow": {
                    "instructions": "Verify MM-940 and move to DONE if it is a PASS",
                    "runtime": {"mode": "claude_code"},
                    "tool": {
                        "type": "skill",
                        "name": "pr-resolver",
                    },
                    "git": {"branch": "main"},
                }
            },
        },
    )

    assert response.status_code == 422
    assert (
        response.json()["detail"]["message"]
        == "pr-resolver requires an explicit pull request selector. In the "
        "dashboard, select the pr-resolver Skill and fill in Pull request with a "
        "PR number, PR URL, or head branch. API callers can set "
        "payload.task.inputs.pr (or payload.workflow.inputs.pr); Skill/Tool "
        "inputs named pr or branch, git.startingBranch, and a non-default "
        "git.branch are also accepted. A default checkout branch such as main "
        "does not identify a PR."
    )
    service.create_execution.assert_not_awaited()

def test_create_task_shaped_execution_allows_pr_resolver_with_starting_branch(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "workflow": {
                    "runtime": {"mode": "claude_code"},
                    "tool": {
                        "type": "skill",
                        "name": "pr-resolver",
                    },
                    "git": {"startingBranch": "feature/resolve-pr"},
                }
            },
        },
    )

    assert response.status_code == 201
    called_kwargs = service.create_execution.await_args.kwargs
    assert called_kwargs["title"] == "PR Resolver: feature/resolve-pr"
    initial_parameters = service.create_execution.await_args.kwargs[
        "initial_parameters"
    ]
    assert initial_parameters["workflow"]["title"] == "PR Resolver: feature/resolve-pr"
    assert initial_parameters["workflow"]["git"] == {
        "startingBranch": "feature/resolve-pr",
    }
    assert initial_parameters["knownRefs"] == ["feature/resolve-pr"]


def test_create_task_shaped_execution_allows_pr_resolver_with_non_default_git_branch(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "workflow": {
                    "runtime": {"mode": "claude_code"},
                    "tool": {
                        "type": "skill",
                        "name": "pr-resolver",
                    },
                    "git": {"branch": "feature/resolve-pr"},
                }
            },
        },
    )

    assert response.status_code == 201
    called_kwargs = service.create_execution.await_args.kwargs
    assert called_kwargs["title"] == "PR Resolver: feature/resolve-pr"
    initial_parameters = called_kwargs["initial_parameters"]
    assert initial_parameters["workflow"]["title"] == "PR Resolver: feature/resolve-pr"
    assert initial_parameters["workflow"]["git"] == {
        "branch": "feature/resolve-pr",
    }
    assert initial_parameters["knownRefs"] == ["feature/resolve-pr"]


def test_create_task_shaped_execution_allows_pr_resolver_with_numeric_pr_selector(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "workflow": {
                    "runtime": {"mode": "claude_code"},
                    "tool": {
                        "type": "skill",
                        "name": "pr-resolver",
                    },
                    "inputs": {"pr": 2733},
                }
            },
        },
    )

    assert response.status_code == 201
    initial_parameters = service.create_execution.await_args.kwargs[
        "initial_parameters"
    ]
    assert initial_parameters["workflow"]["inputs"] == {"pr": 2733}


def test_create_task_shaped_execution_synthesizes_generic_title(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "workflow": {
                    "title": "Run",
                    "runtime": {"mode": "claude_code"},
                    "tool": {
                        "type": "skill",
                        "name": "jira-verify",
                        "inputs": {"issueKey": "KANDY-123"},
                    },
                }
            },
        },
    )

    assert response.status_code == 201
    called_kwargs = service.create_execution.await_args.kwargs
    assert called_kwargs["title"] == "Jira Verify: KANDY-123"
    initial_parameters = called_kwargs["initial_parameters"]
    assert initial_parameters["workflow"]["title"] == "Jira Verify: KANDY-123"


def test_create_task_shaped_execution_enriches_github_issue_preset_title(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "repository": "MoonLadderStudios/MoonMind",
                "workflow": {
                    "title": "GitHub Issue Implement",
                    "instructions": "Implement the selected GitHub issue.",
                    "runtime": {"mode": "claude_code"},
                    "appliedStepTemplates": [
                        {
                            "slug": "github-issue-implement",
                            "stepIds": ["step-1"],
                        }
                    ],
                    "tool": {
                        "type": "skill",
                        "name": "github.load_issue_preset_brief",
                    },
                    "steps": [
                        {
                            "id": "step-1",
                            "title": "Load GitHub issue brief",
                            "instructions": "Load the selected GitHub issue.",
                            "tool": {
                                "type": "skill",
                                "name": "github.load_issue_preset_brief",
                            },
                        }
                    ],
                    "inputs": {
                        "github_issue": {
                            "repository": "MoonLadderStudios/MoonMind",
                            "number": 3143,
                            "title": "Improve generated workflow titles",
                        },
                        "github_issue_ref": "MoonLadderStudios/MoonMind#3143",
                    },
                }
            },
        },
    )

    assert response.status_code == 201
    called_kwargs = service.create_execution.await_args.kwargs
    expected = (
        "GitHub Issue Implement: MoonLadderStudios/MoonMind#3143 — "
        "Improve generated workflow titles"
    )
    assert called_kwargs["title"] == expected
    assert called_kwargs["initial_parameters"]["workflow"]["title"] == expected


def test_create_task_shaped_execution_synthesizes_issue_pr_title_without_repo(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "workflow": {
                    "title": "Run",
                    "runtime": {"mode": "claude_code"},
                    "repository": "MoonLadderStudios/MoonMind",
                    "tool": {
                        "type": "skill",
                        "name": "jira-pr-verify",
                        "inputs": {
                            "issueKey": "KANDY-123",
                            "pullRequestUrl": "https://github.com/org/repo/pull/456",
                            "repository": "org/repo",
                        },
                    },
                }
            },
        },
    )

    assert response.status_code == 201
    called_kwargs = service.create_execution.await_args.kwargs
    assert called_kwargs["title"] == "Jira PR Verify: KANDY-123 — PR #456"
    initial_parameters = called_kwargs["initial_parameters"]
    assert (
        initial_parameters["workflow"]["title"]
        == "Jira PR Verify: KANDY-123 — PR #456"
    )


def test_create_task_shaped_execution_keeps_meaningful_title_after_synthesis(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "workflow": {
                    "title": "Verify auth redirect fix",
                    "runtime": {"mode": "claude_code"},
                    "tool": {
                        "type": "skill",
                        "name": "jira-pr-verify",
                        "inputs": {
                            "issueKey": "KANDY-123",
                            "pullRequestUrl": "https://github.com/org/repo/pull/456",
                        },
                    },
                }
            },
        },
    )

    assert response.status_code == 201
    called_kwargs = service.create_execution.await_args.kwargs
    assert called_kwargs["title"] == "Verify auth redirect fix"
    initial_parameters = called_kwargs["initial_parameters"]
    assert initial_parameters["workflow"]["title"] == "Verify auth redirect fix"


def test_create_task_shaped_submit_accepts_task_payload_pr_resolver(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()

    response = test_client.post(
        "/api/executions",
        json={
            "type": "task",
            "payload": {
                "repository": "MoonLadderStudios/MoonMind",
                "targetRuntime": "claude_code",
                "task": {
                    "instructions": "Resolve the current branch PR.",
                    "runtime": {"mode": "claude_code"},
                    "publish": {"mode": "none"},
                    "skills": {"include": [{"name": "pr-resolver"}]},
                },
            },
        },
    )

    assert response.status_code == 201
    initial_parameters = service.create_execution.await_args.kwargs[
        "initial_parameters"
    ]
    assert initial_parameters["requestType"] == "task"
    assert initial_parameters["workflow"]["skills"] == {
        "include": [{"name": "pr-resolver"}]
    }
    assert initial_parameters["workflow"]["publish"] == {"mode": "none"}


@pytest.fixture
def caller_runtime_profile_session(client) -> SimpleNamespace:
    provider_profile = ManagedAgentProviderProfile(
        profile_id="codex_default",
        runtime_id="codex_cli",
        provider_id="openai",
        enabled=True,
        default_model="gpt-profile-default",
        default_effort="low",
        model_tiers=[],
        default_model_tier=None,
    )

    async def get_row(model, key):
        if model is TemporalExecutionCanonicalRecord and key == "mm:parent-task":
            # These inheritance tests have an admitted parent without an
            # assessment policy; model selection reads the canonical source.
            parent = client[1].describe_execution.return_value
            return SimpleNamespace(**{**vars(parent), "run_id": "parent-run"})
        if model is ManagedAgentProviderProfile and key == provider_profile.profile_id:
            return provider_profile
        return None

    async def execute(statement):
        if statement.column_descriptions[0].get("entity") is ManagedAgentProviderProfile:
            return _ExecuteResult([provider_profile])
        return _ExecuteResult([])

    return SimpleNamespace(
        get=AsyncMock(side_effect=get_row), execute=AsyncMock(side_effect=execute)
    )


@pytest.mark.parametrize("inheritance", ["caller", "parent"])
def test_create_task_shaped_execution_inherits_caller_runtime(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
    caller_runtime_profile_session: SimpleNamespace,
    inheritance: str,
) -> None:
    test_client, service, user = client
    service.create_execution.return_value = _build_execution_record()
    test_client.app.dependency_overrides[get_instance_access_optional] = (
        lambda: OperatorAdmission(via="loopback")
    )
    db_session = caller_runtime_profile_session
    test_client.app.dependency_overrides[get_async_session] = lambda: db_session
    service.describe_execution.return_value = SimpleNamespace(
        workflow_id="mm:parent-task",
        owner_id=str(user.id),
        parameters={
            "targetRuntime": "codex",
            "model": "stale-resolved-preview",
            "effort": "medium",
            "workflow": {
                "runtime": {
                    "executionProfileRef": "codex_default",
                    "model": "gpt-5.4",
                    "effort": "high",
                }
            },
        },
        memo={},
        search_attributes={},
    )

    response = test_client.post(
        "/api/executions",
        headers=(
            {
                "X-MoonMind-Task-Workflow-Id": "mm:parent-task",
                "X-MoonMind-Agent-Run-Identifier": "agent-run-1",
            }
            if inheritance == "caller"
            else {}
        ),
        json={
            "type": "workflow",
            "payload": {
                "runtimeInheritance": inheritance,
                **(
                    {"parentWorkflowId": "mm:parent-task"}
                    if inheritance == "parent"
                    else {}
                ),
                "repository": "MoonLadderStudios/MoonMind",
                "requiredCapabilities": ["gh"],
                "workflow": {
                    "title": "feature/example",
                    "instructions": "Resolve PR #42 on branch `feature/example`.",
                    "skill": {"name": "pr-resolver"},
                    "inputs": {"repo": "MoonLadderStudios/MoonMind", "pr": "42"},
                },
            },
        },
    )

    assert response.status_code == 201, response.text
    db_session.get.assert_any_await(ManagedAgentProviderProfile, "codex_default")
    service.create_execution.assert_awaited_once()
    initial_parameters = service.create_execution.await_args.kwargs[
        "initial_parameters"
    ]
    assert initial_parameters["parentWorkflowId"] == "mm:parent-task"
    if inheritance == "parent":
        assert "executionPrincipal" not in initial_parameters
    assert initial_parameters["targetRuntime"] == "codex_cli"
    assert initial_parameters["profileId"] == "codex_default"
    assert initial_parameters["requestedModel"] == "gpt-5.4"
    assert initial_parameters["modelSource"] == "task_override"
    assert initial_parameters["model"] == "gpt-5.4"
    assert initial_parameters["effort"] == "high"
    runtime = initial_parameters["workflow"]["runtime"]
    assert runtime == {
        "mode": "codex_cli",
        "model": "gpt-5.4",
        "effort": "high",
        "executionProfileRef": "codex_default",
    }


def _execution_fanout_token(*, parent_workflow_id: str = "mm:parent-task") -> str:
    return mint_execution_fanout_capability(
        secret=str(settings.security.JWT_SECRET_KEY),
        parent_workflow_id=parent_workflow_id,
        agent_run_id="agent-run-1",
        step_id="step-1",
        session_id="session-1",
        runtime_id="codex_cli",
        source_kind="omnigent",
        lifetime_seconds=300,
    )


def test_create_task_shaped_execution_accepts_scoped_fanout_bearer(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
    caller_runtime_profile_session: SimpleNamespace,
) -> None:
    test_client, service, user = client
    for dependency in tuple(test_client.app.dependency_overrides):
        if getattr(dependency, "__name__", "") in {
            "_current_user_fallback",
            "_strict_current_user",
            "_optional_current_user",
            "get_instance_access",
            "get_instance_access_optional",
        }:
            test_client.app.dependency_overrides[dependency] = lambda: None
    service.create_execution.return_value = _build_execution_record(
        owner_id=str(user.id)
    )
    service.describe_execution.return_value = SimpleNamespace(
        workflow_id="mm:parent-task",
        owner_id=user.id,
        owner_type="user",
        parameters={
            "targetRuntime": "codex",
            "model": "gpt-5.4",
            "effort": "high",
            "workflow": {"runtime": {"executionProfileRef": "codex_default"}},
        },
        memo={},
        search_attributes={},
    )

    db_session = caller_runtime_profile_session
    test_client.app.dependency_overrides[get_async_session] = lambda: db_session
    response = test_client.post(
        "/api/executions",
        headers={
            "Authorization": f"Bearer {_execution_fanout_token()}",
            "X-MoonMind-Execution-Fanout": "v1",
        },
        json={
            "type": "workflow",
            "payload": {
                "runtimeInheritance": "caller",
                "repository": "MoonLadderStudios/MoonMind",
                "workflow": {
                    "title": "feature/example",
                    "instructions": "Resolve PR #42.",
                    "idempotencyKey": "parent:pr:42",
                    "skill": {"name": "pr-resolver"},
                    "inputs": {"repo": "MoonLadderStudios/MoonMind", "pr": "42"},
                },
            },
        },
    )

    assert response.status_code == 201, response.text
    db_session.get.assert_any_await(ManagedAgentProviderProfile, "codex_default")
    service.create_execution.assert_awaited_once()
    initial_parameters = service.create_execution.await_args.kwargs[
        "initial_parameters"
    ]
    assert initial_parameters["parentWorkflowId"] == "mm:parent-task"
    assert initial_parameters["targetRuntime"] == "codex_cli"
    assert initial_parameters["profileId"] == "codex_default"
    assert initial_parameters["workflow"]["runtime"]["executionProfileRef"] == (
        "codex_default"
    )
    assert service.create_execution.await_args.kwargs["owner_id"] == user.id
    assert service.create_execution.await_args.kwargs["owner_type"] == "user"


_ASSESSMENT_SCOPE = {
    "assessmentRef": "assessment-1",
    "profileRefs": ["source-scan"],
    "actionClasses": ["source-analysis"],
    "targets": [{"workspacePath": "app"}],
    "exclusions": ["app/vendor"],
    "maxJobs": 2,
    "maxJobSeconds": 600,
    "evidenceIntent": "Source findings",
}


def _assessment_workflow_request(scope: Any) -> dict[str, Any]:
    return {
        "type": "workflow",
        "payload": {
            "repository": "MoonLadderStudios/MoonMind",
            "assessmentScope": scope,
            "workflow": {
                "instructions": "Assess the admitted app routes.",
                "runtime": {"mode": "codex"},
            },
        },
    }


def test_new_assessment_scope_requires_record_backed_review(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client
    admission = OperatorAdmission(via="loopback")
    for dependency in tuple(test_client.app.dependency_overrides):
        if getattr(dependency, "__name__", "") in {
            "get_instance_access",
            "get_instance_access_optional",
            "_current_user_fallback",
            "_strict_current_user",
            "_optional_current_user",
        }:
            test_client.app.dependency_overrides[dependency] = lambda: admission
    response = test_client.post(
        "/api/executions", json=_assessment_workflow_request(_ASSESSMENT_SCOPE)
    )
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "assessment_review_required"
    service.create_execution.assert_not_awaited()


@pytest.mark.parametrize(
    "scope",
    [
        {"assessmentRef": "assessment-1"},
        {**_ASSESSMENT_SCOPE, "maxJobs": 0},
        {**_ASSESSMENT_SCOPE, "credentialRefs": ["github"]},
        "assessment-1",
    ],
)
def test_create_execution_rejects_malformed_assessment_scope(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
    scope: Any,
) -> None:
    test_client, service, _user = client

    task_shaped = test_client.post(
        "/api/executions", json=_assessment_workflow_request(scope)
    )
    direct = test_client.post(
        "/api/executions",
        json={
            "workflowType": "MoonMind.UserWorkflow",
            "planArtifactRef": "art_plan",
            "initialParameters": {"assessmentScope": scope},
        },
    )

    # Never a silently unscoped run.
    for response in (task_shaped, direct):
        assert response.status_code == 422, response.text
        assert response.json()["detail"]["code"] == "invalid_assessment_scope"
    service.create_execution.assert_not_awaited()


def test_execution_fanout_cannot_admit_an_assessment_scope(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, user = client
    for dependency in tuple(test_client.app.dependency_overrides):
        if getattr(dependency, "__name__", "") in {
            "_current_user_fallback",
            "_strict_current_user",
            "_optional_current_user",
            "get_instance_access",
            "get_instance_access_optional",
        }:
            test_client.app.dependency_overrides[dependency] = lambda: None
    service.describe_execution.return_value = SimpleNamespace(
        workflow_id="mm:parent-task",
        owner_id=user.id,
        owner_type="user",
        parameters={"targetRuntime": "codex"},
        memo={},
        search_attributes={},
    )

    response = test_client.post(
        "/api/executions",
        headers={
            "Authorization": f"Bearer {_execution_fanout_token()}",
            "X-MoonMind-Execution-Fanout": "v1",
        },
        json={
            "type": "workflow",
            "payload": {
                "runtimeInheritance": "caller",
                "repository": "MoonLadderStudios/MoonMind",
                "assessmentScope": _ASSESSMENT_SCOPE,
                "workflow": {
                    "instructions": "Assess as a child.",
                    "idempotencyKey": "parent:assess:1",
                },
            },
        },
    )

    # A child run cannot claim or widen operator assessment authority.
    assert response.status_code == 403, response.text
    assert response.json()["detail"]["code"] == "assessment_scope_denied"
    service.create_execution.assert_not_awaited()


def test_execution_fanout_cannot_author_recovery_or_profile_snapshots(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    """The machine envelope cannot turn submitted metadata into root authority."""

    test_client, service, user = client
    for dependency in tuple(test_client.app.dependency_overrides):
        if getattr(dependency, "__name__", "") in {
            "_current_user_fallback",
            "_strict_current_user",
            "_optional_current_user",
            "get_instance_access",
            "get_instance_access_optional",
        }:
            test_client.app.dependency_overrides[dependency] = lambda: None
    service.create_execution.return_value = _build_execution_record(owner_id=str(user.id))
    service.describe_execution.return_value = SimpleNamespace(
        workflow_id="mm:parent-task",
        owner_id=user.id,
        owner_type="user",
        parameters={"targetRuntime": "codex_cli"},
        memo={},
        search_attributes={},
    )
    forged = {
        "recoverySource": {"failedStepId": "forged-step"},
        "recovery_source": {"failed_step_id": "forged-step"},
        "agentProfileSnapshot": {"agentId": "forged-agent"},
    }
    test_client.app.dependency_overrides[get_async_session] = lambda: (
        SimpleNamespace(get=AsyncMock(side_effect=lambda kind, key: (
            SimpleNamespace(**{**vars(service.describe_execution.return_value), "run_id": "parent-run"})
            if kind is TemporalExecutionCanonicalRecord and key == "mm:parent-task"
            else None
        )))
    )
    response = test_client.post(
        "/api/executions",
        headers={
            "Authorization": f"Bearer {_execution_fanout_token()}",
            "X-MoonMind-Execution-Fanout": "v1",
        },
        json={
            "type": "workflow",
            "initialParameters": forged,
            "payload": {
                **forged,
                "runtimeInheritance": "caller",
                "initialParameters": forged,
                "workflow": {
                    **forged,
                    "instructions": "Do the explicitly authored work.",
                    "idempotencyKey": "parent:snapshot-boundary",
                },
            },
        },
    )
    assert response.status_code == 201, response.text
    parameters = service.create_execution.await_args.kwargs["initial_parameters"]
    assert parameters["parentWorkflowId"] == "mm:parent-task"
    for key in forged:
        assert key not in parameters
        assert key not in parameters["workflow"]


def test_execution_fanout_inherits_exact_omnigent_agent_profile(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    """Replay mm:4b70984f through fan-out admission and plan compilation."""

    test_client, service, user = client
    for dependency in tuple(test_client.app.dependency_overrides):
        if getattr(dependency, "__name__", "") in {
            "_current_user_fallback",
            "_strict_current_user",
            "_optional_current_user",
            "get_instance_access",
            "get_instance_access_optional",
        }:
            test_client.app.dependency_overrides[dependency] = lambda: None
    service.create_execution.return_value = _build_execution_record(owner_id=str(user.id))
    digest = "sha256:a40d86b5a425308cebc144392c0ef9d69733a37f7abe005ee0cf0439767e6e91"
    agent_profile = {
        "profileId": "omnigent-opencode-default",
        "version": 11,
        "digest": digest,
    }
    omnigent_selection = {
        "agentProfileRef": agent_profile,
        "launchPolicyRef": "omnigent-on-demand@1",
        "executionTargetRef": "omnigent-opencode@1",
    }
    service.describe_execution.return_value = SimpleNamespace(
        workflow_id="mm:parent-task",
        owner_id=user.id,
        owner_type="user",
        parameters={
            "targetRuntime": "omnigent",
            "model": "opencode/muse-spark-1.2-contributor-free",
            "effort": "xhigh",
            "profileId": "opencode-zen-free",
            "agentProfile": agent_profile,
            "agentProfileSnapshot": {
                **agent_profile,
                "providerProfileRef": "opencode-zen-free",
            },
            "omnigent": omnigent_selection,
            "workflow": {
                "runtime": {
                    "mode": "omnigent",
                    "model": "opencode/muse-spark-1.2-contributor-free",
                    "effort": "xhigh",
                    "profileId": "opencode-zen-free",
                    "executionProfileRef": "opencode-zen-free",
                }
            },
        },
        memo={},
        search_attributes={},
    )
    provider_profile = SimpleNamespace(
        profile_id="opencode-zen-free",
        runtime_id="opencode",
        provider_id="opencode",
        default_model="opencode/muse-spark-1.2-contributor-free",
        default_effort="xhigh",
        model_tiers=[],
        default_model_tier=None,
        enabled=True,
        auth_state="connected",
        disabled_reason=None,
    )
    db_session = SimpleNamespace(
        get=AsyncMock(
            side_effect=lambda kind, key: (
                SimpleNamespace(**{**vars(service.describe_execution.return_value), "run_id": "parent-run"})
                if kind is TemporalExecutionCanonicalRecord and key == "mm:parent-task"
                else provider_profile if kind is ManagedAgentProviderProfile else None
            )
        ),
        commit=AsyncMock(),
        refresh=AsyncMock(),
    )
    test_client.app.dependency_overrides[get_async_session] = lambda: db_session
    snapshot = {
        "schemaVersion": "moonmind.omnigent-agent-profile-snapshot.v1",
        **agent_profile,
        "providerProfileRef": "opencode-zen-free",
        "executionProfileRef": "omnigent-opencode@1",
        "allowedLaunchPolicyRefs": [
            "omnigent-on-demand@1",
            "opencode-on-demand@1",
        ],
        "launchPolicyRef": "omnigent-on-demand@1",
        "agentId": "opencode-native-ui",
        "document": {
            "model": {"settings": {}},
            "rag": {},
            "capture": {"stream": True},
            "workspace": {"mutation": "allowed"},
            "harness": {"id": "opencode-native"},
            "schemaVersion": "moonmind.omnigent-agent-profile.v2",
        },
    }
    plan_binding = OmnigentExecutionPlanBinding(
        planRef="omnigent-execution-plan:sha256:" + "b" * 64,
        planDigest="sha256:" + "b" * 64,
        planArtifactRef="art_inherited_plan",
        taskInputSnapshotRef="art_inherited_task",
        taskInputSnapshotDigest="sha256:" + "c" * 64,
    )
    profile_resolver = AsyncMock(return_value=snapshot)
    compile_plan = AsyncMock(
        return_value=_compiled_plan_result(
            binding=plan_binding,
            artifact_refs=("art_profile", "art_skills", "art_inherited_plan"),
            resolved_skillset_ref="art_skills",
        )
    )

    with (
        patch(
            "api_service.api.routers.executions.resolve_agent_profile_snapshot",
            new=profile_resolver,
        ),
        patch(
            "api_service.services.omnigent_execution_plan_service.persist_json_artifact",
            new=AsyncMock(
                return_value=("art_inherited_task", "sha256:" + "c" * 64)
            ),
        ),
        patch(
            "api_service.services.omnigent_execution_plan_service.compile_and_persist_execution_plan",
            new=compile_plan,
        ),
        patch(
            "api_service.api.routers.executions.get_temporal_artifact_service",
            return_value=SimpleNamespace(),
        ),
    ):
        response = test_client.post(
            "/api/executions",
            headers={
                "Authorization": f"Bearer {_execution_fanout_token()}",
                "X-MoonMind-Execution-Fanout": "v1",
            },
            json={
                "type": "workflow",
                "payload": {
                    "runtimeInheritance": "caller",
                    "repository": "MoonLadderStudios/MoonMind",
                    "workflow": {
                        "instructions": "Resolve PR #3861.",
                        "idempotencyKey": "parent:pr:3861",
                        "skill": {"name": "pr-resolver"},
                        "inputs": {
                            "repo": "MoonLadderStudios/MoonMind",
                            "pr": "3861",
                        },
                    },
                },
            },
        )

    assert response.status_code == 201, response.text
    assert profile_resolver.await_args.kwargs["selection"] == {
        **agent_profile,
        "providerProfileRef": "opencode-zen-free",
        "launchPolicyRef": "omnigent-on-demand@1",
    }
    compile_parameters = compile_plan.await_args.kwargs["initial_parameters"]
    assert compile_parameters["profileId"] == "opencode-zen-free"
    assert compile_parameters["model"] == (
        "opencode/muse-spark-1.2-contributor-free"
    )
    assert compile_parameters["omnigent"]["executionTargetRef"] == (
        "omnigent-opencode@1"
    )
    assert compile_parameters["parentWorkflowId"] == "mm:parent-task"


@pytest.mark.parametrize(
    "request_body, expected_message",
    [
        (
            {"workflowType": "MoonMind.UserWorkflow"},
            "task or workflow child requests only",
        ),
        (
            {
                "type": "workflow",
                "schedule": {"cron": "0 * * * *"},
                "payload": {
                    "runtimeInheritance": "caller",
                    "workflow": {"idempotencyKey": "child-1"},
                },
            },
            "cannot create recurring or delayed schedules",
        ),
    ],
)
def test_execution_fanout_rejects_non_child_or_scheduled_shapes(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
    request_body: dict[str, Any],
    expected_message: str,
) -> None:
    test_client, service, _user = client

    response = test_client.post(
        "/api/executions",
        headers={
            "Authorization": f"Bearer {_execution_fanout_token()}",
            "X-MoonMind-Execution-Fanout": "v1",
        },
        json=request_body,
    )

    assert response.status_code == 422
    assert expected_message in response.json()["detail"]["message"]
    service.create_execution.assert_not_awaited()


def test_create_task_shaped_execution_rejects_caller_inheritance_for_user(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "runtimeInheritance": "caller",
                "workflow": {
                    "title": "feature/example",
                    "instructions": "Resolve PR #42 on branch `feature/example`.",
                    "skill": {"name": "pr-resolver"},
                    "inputs": {"repo": "MoonLadderStudios/MoonMind", "pr": "42"},
                },
            },
        },
    )

    assert response.status_code == 422
    assert response.json()["detail"] == {
        "code": "runtime_inheritance_requires_workflow_principal",
        "message": 'runtimeInheritance="caller" requires a workflow-scoped principal.',
    }
    service.create_execution.assert_not_awaited()


def test_create_task_shaped_execution_forwards_input_attachments(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MM-367: objective and step attachment refs reach MoonMind.UserWorkflow parameters."""

    test_client, service, _user = client
    monkeypatch.setattr(settings.workflow, "agent_job_attachment_enabled", True)
    service.create_execution.return_value = _build_execution_record()
    db_session = _artifact_session(
        [
            SimpleNamespace(
                artifact_id="art_01OBJECTIVEINPUT00000000",
                status=TemporalArtifactStatus.COMPLETE,
                content_type="image/png",
                size_bytes=10,
            ),
            SimpleNamespace(
                artifact_id="art_01STEPINPUT000000000000",
                status=TemporalArtifactStatus.COMPLETE,
                content_type="image/png",
                size_bytes=20,
            ),
        ]
    )
    test_client.app.dependency_overrides[get_async_session] = lambda: db_session

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "repository": "Moon/Mind",
                "targetRuntime": "codex",
                "workflow": {
                    "instructions": "Inspect submitted screenshots.",
                    "inputAttachments": [
                        {
                            "artifactId": "art_01OBJECTIVEINPUT00000000",
                            "filename": "same-name.png",
                            "contentType": "image/png",
                            "sizeBytes": 10,
                        }
                    ],
                    "steps": [
                        {
                            "instructions": "Inspect the step screenshot.",
                            "inputAttachments": [
                                {
                                    "artifactId": "art_01STEPINPUT000000000000",
                                    "filename": "same-name.png",
                                    "contentType": "image/png",
                                    "sizeBytes": 20,
                                }
                            ],
                        }
                    ],
                },
            },
        },
    )

    assert response.status_code == 201
    initial_parameters = service.create_execution.await_args.kwargs[
        "initial_parameters"
    ]
    assert initial_parameters["workflow"]["inputAttachments"] == [
        {
            "artifactId": "art_01OBJECTIVEINPUT00000000",
            "filename": "same-name.png",
            "contentType": "image/png",
            "sizeBytes": 10,
        }
    ]
    assert initial_parameters["workflow"]["steps"][0]["inputAttachments"] == [
        {
            "artifactId": "art_01STEPINPUT000000000000",
            "filename": "same-name.png",
            "contentType": "image/png",
            "sizeBytes": 20,
        }
    ]
    assert initial_parameters["workflow"]["steps"][0]["id"] == "step-1"

def test_create_task_shaped_execution_normalizes_snake_case_input_attachments(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MM-367: router normalization accepts Pydantic field-name aliases."""

    test_client, service, _user = client
    monkeypatch.setattr(settings.workflow, "agent_job_attachment_enabled", True)
    service.create_execution.return_value = _build_execution_record()
    db_session = _artifact_session(
        [
            SimpleNamespace(
                artifact_id="art_01OBJECTIVEINPUT00000000",
                status=TemporalArtifactStatus.COMPLETE,
                content_type="image/png",
                size_bytes=10,
            ),
            SimpleNamespace(
                artifact_id="art_01STEPINPUT000000000000",
                status=TemporalArtifactStatus.COMPLETE,
                content_type="image/png",
                size_bytes=20,
            ),
        ]
    )
    test_client.app.dependency_overrides[get_async_session] = lambda: db_session

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "repository": "Moon/Mind",
                "targetRuntime": "codex",
                "workflow": {
                    "instructions": "Inspect submitted screenshots.",
                    "input_attachments": [
                        {
                            "artifactId": "art_01OBJECTIVEINPUT00000000",
                            "filename": "objective.png",
                            "contentType": "image/png",
                            "sizeBytes": 10,
                        }
                    ],
                    "steps": [
                        {
                            "instructions": "Inspect the step screenshot.",
                            "input_attachments": [
                                {
                                    "artifactId": "art_01STEPINPUT000000000000",
                                    "filename": "step.png",
                                    "contentType": "image/png",
                                    "sizeBytes": 20,
                                }
                            ],
                        }
                    ],
                },
            },
        },
    )

    assert response.status_code == 201
    initial_parameters = service.create_execution.await_args.kwargs[
        "initial_parameters"
    ]
    assert initial_parameters["workflow"]["inputAttachments"] == [
        {
            "artifactId": "art_01OBJECTIVEINPUT00000000",
            "filename": "objective.png",
            "contentType": "image/png",
            "sizeBytes": 10,
        }
    ]
    step_payload = initial_parameters["workflow"]["steps"][0]
    assert step_payload["id"] == "step-1"
    assert step_payload["inputAttachments"] == [
        {
            "artifactId": "art_01STEPINPUT000000000000",
            "filename": "step.png",
            "contentType": "image/png",
            "sizeBytes": 20,
        }
    ]
    assert "input_attachments" not in step_payload

def test_create_task_shaped_execution_uses_nonblank_step_id_fallback(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    test_client, service, _user = client
    monkeypatch.setattr(settings.workflow, "agent_job_attachment_enabled", True)
    service.create_execution.return_value = _build_execution_record()
    db_session = _artifact_session(
        [
            SimpleNamespace(
                artifact_id="art_01STEPINPUT000000000000",
                status=TemporalArtifactStatus.COMPLETE,
                content_type="image/png",
                size_bytes=20,
            ),
        ]
    )
    test_client.app.dependency_overrides[get_async_session] = lambda: db_session

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "repository": "Moon/Mind",
                "targetRuntime": "codex",
                "workflow": {
                    "instructions": "Inspect submitted screenshot.",
                    "steps": [
                        {
                            "id": "   ",
                            "stepRef": "review-step",
                            "instructions": "Inspect the step screenshot.",
                            "inputAttachments": [
                                {
                                    "artifactId": "art_01STEPINPUT000000000000",
                                    "filename": "step.png",
                                    "contentType": "image/png",
                                    "sizeBytes": 20,
                                }
                            ],
                        }
                    ],
                },
            },
        },
    )

    assert response.status_code == 201
    initial_parameters = service.create_execution.await_args.kwargs[
        "initial_parameters"
    ]
    assert initial_parameters["workflow"]["steps"][0]["id"] == "review-step"

def test_create_task_shaped_execution_preserves_canonical_mm627_task_shape(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    test_client, service, _user = client
    monkeypatch.setattr(settings.workflow, "agent_job_attachment_enabled", True)
    service.create_execution.return_value = _build_execution_record()
    test_client.app.dependency_overrides[get_async_session] = lambda: _artifact_session(
        [
            SimpleNamespace(
                artifact_id="art_01MM627OBJECTIVE000000000",
                status=TemporalArtifactStatus.COMPLETE,
                content_type="image/png",
                size_bytes=10,
            ),
            SimpleNamespace(
                artifact_id="art_01MM627STEP00000000000000",
                status=TemporalArtifactStatus.COMPLETE,
                content_type="image/png",
                size_bytes=20,
            ),
        ]
    )

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "repository": "Moon/Mind",
                "targetRuntime": "codex",
                "workflow": {
                    "title": "MM-627 canonical task payload",
                    "instructions": "Preserve the submitted task exactly.",
                    "dependsOn": ["mm:dep-1"],
                    "runtime": {
                        "mode": "codex",
                        "model": "gpt-5-codex",
                        "effort": "high",
                    },
                    "publish": {"mode": "pr", "baseBranch": "main"},
                    "git": {"branch": "feature/mm-627"},
                    "inputAttachments": [
                        {
                            "artifactId": "art_01MM627OBJECTIVE000000000",
                            "filename": "objective.png",
                            "contentType": "image/png",
                            "sizeBytes": 10,
                        }
                    ],
                    "steps": [
                        {
                            "id": "step-1",
                            "title": "Inspect step",
                            "instructions": "Inspect the step screenshot.",
                            "source": {
                                "kind": "jira",
                                "issueKey": "MM-627",
                            },
                            "storyOutput": {"mode": "jira"},
                            "jiraOrchestration": {
                                "issueKey": "MM-627",
                                "preset": "jira-orchestrate",
                            },
                            "inputAttachments": [
                                {
                                    "artifactId": "art_01MM627STEP00000000000000",
                                    "filename": "step.png",
                                    "contentType": "image/png",
                                    "sizeBytes": 20,
                                }
                            ],
                        }
                    ],
                    "storyOutput": {"mode": "jira"},
                    "authoredPresets": [
                        {"slug": "jira-orchestrate"}
                    ],
                    "appliedStepTemplates": [
                        {
                            "slug": "jira-implementation",
                            "stepIds": ["step-1"],
                        }
                    ],
                },
            },
        },
    )

    assert response.status_code == 201
    initial_parameters = service.create_execution.await_args.kwargs[
        "initial_parameters"
    ]
    task = initial_parameters["workflow"]
    assert task["git"] == {"branch": "feature/mm-627"}
    assert task["runtime"] == {
        "mode": "codex_cli",
        "model": "gpt-5-codex",
        "effort": "high",
        "providerProfileRef": "test-codex_cli",
    }
    assert task["publish"]["mode"] == "pr"
    assert task["dependsOn"] == ["mm:dep-1"]
    assert task["storyOutput"] == {"mode": "jira"}
    assert task["authoredPresets"] == [{"slug": "jira-orchestrate"}]
    assert task["appliedStepTemplates"] == [
        {
            "slug": "jira-implementation",
            "stepIds": ["step-1"],
        }
    ]
    assert task["inputAttachments"][0]["artifactId"] == "art_01MM627OBJECTIVE000000000"
    assert task["steps"][0]["id"] == "step-1"
    assert task["steps"][0]["source"] == {"kind": "jira", "issueKey": "MM-627"}
    assert task["steps"][0]["inputAttachments"][0]["artifactId"] == (
        "art_01MM627STEP00000000000000"
    )

@pytest.mark.parametrize(
    "task_payload",
    [
        {"instructions": "Run task.", "git": {"targetBranch": "feature/legacy"}},
        {"instructions": "Run task.", "targetBranch": "feature/legacy"},
    ],
)
def test_create_task_shaped_execution_rejects_legacy_target_branch_aliases(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
    task_payload: dict[str, Any],
) -> None:
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "repository": "Moon/Mind",
                "targetRuntime": "codex",
                "workflow": task_payload,
            },
        },
    )

    assert response.status_code == 422
    assert "targetBranch" in response.json()["detail"]["message"]
    service.create_execution.assert_not_awaited()

@pytest.mark.parametrize(
    ("skill_name", "publish_mode", "inputs"),
    [
        ("batch-pr-resolver", "none", {"repo": "Moon/Mind"}),
        ("pr-resolver", "auto", {"repo": "Moon/Mind", "pr": 123}),
    ],
)
def test_create_task_shaped_execution_accepts_provider_repository_for_resolvers(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
    skill_name: str,
    publish_mode: str,
    inputs: dict[str, Any],
) -> None:
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()

    repository_target = {
        "provider": "git",
        "connectionRef": "repository-connection:git-default",
        "repository": {"name": "Moon/Mind"},
        "branch": {"name": "main"},
    }

    response = test_client.post(
        "/api/executions",
        json={
            "type": "task",
            "payload": {
                "repository": repository_target,
                "targetRuntime": "codex",
                "task": {
                    "instructions": "Resolve pull requests.",
                    "skill": {"name": skill_name},
                    "inputs": inputs,
                    "publish": {"mode": publish_mode},
                },
            },
        },
    )

    assert response.status_code == 201, response.json()
    create_kwargs = service.create_execution.await_args.kwargs
    assert create_kwargs["repository"] == "Moon/Mind"
    assert create_kwargs["initial_parameters"]["repository"] == repository_target


_NO_PUBLISH_TASK = {"instructions": "Summarize.", "publish": {"mode": "none"}}


@pytest.mark.parametrize(
    ("submitted", "expected_repository", "expected_access"),
    [
        # Omitted source and branch: scratch with no repository or credential.
        ({}, None, ("", False)),
        # Explicit anonymous read; the omitted branch stays omitted so the
        # source adapter clones the remote default.
        (
            {
                "repository": "Moon/Mind",
                "workspace": {
                    "workspaceSource": {
                        "kind": "repository",
                        "accessMode": "anonymous",
                    }
                },
            },
            "Moon/Mind",
            ("", True),
        ),
        (
            {
                "workspace": {
                    "workspaceSource": {
                        "kind": "repository",
                        "repository": "Moon/Mind",
                        "accessMode": "anonymous",
                    }
                }
            },
            "Moon/Mind",
            ("", True),
        ),
    ],
)
def test_create_execution_hands_authored_workspace_source_to_run_parameters(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
    submitted: dict[str, Any],
    expected_repository: str | None,
    expected_access: tuple[str, bool],
) -> None:
    """MoonLadderStudios/MoonMind#2615: no-repository admission keeps its source."""
    from moonmind.workflows.executions.repository_contract import (
        authored_repository_access,
    )

    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()

    response = test_client.post(
        "/api/executions",
        json={
            "type": "task",
            "payload": {
                "targetRuntime": "codex",
                "task": dict(_NO_PUBLISH_TASK),
                **copy.deepcopy(submitted),
            },
        },
    )

    assert response.status_code == 201, response.json()
    create_kwargs = service.create_execution.await_args.kwargs
    parameters = create_kwargs["initial_parameters"]
    assert create_kwargs["repository"] == expected_repository
    # Run and its planner read the repository a source names only here.
    assert parameters.get("repository") == expected_repository
    if "workspace" in submitted:
        assert parameters["workspaceSpec"] == submitted["workspace"]
    else:
        assert "workspaceSpec" not in parameters
    assert "repositoryBranch" not in parameters
    assert authored_repository_access(parameters) == expected_access


def test_input_snapshot_records_admitted_workspace_source() -> None:
    from api_service.api.routers.executions import (
        _build_original_workflow_input_snapshot_payload,
        _snapshot_source_payload_from_parameters,
    )

    workspace = {"workspaceSource": {"kind": "repository", "accessMode": "anonymous"}}
    source, workflow = _snapshot_source_payload_from_parameters(
        {
            "repository": "Moon/Mind",
            "workspaceSpec": copy.deepcopy(workspace),
            "workflow": dict(_NO_PUBLISH_TASK),
        }
    )
    snapshot = _build_original_workflow_input_snapshot_payload(
        source_kind="create", payload=source, task_payload=workflow
    )

    assert snapshot["draft"]["workspace"] == workspace
    assert snapshot["draft"]["repository"] == "Moon/Mind"


_ANONYMOUS_WORKSPACE = {
    "workspaceSource": {
        "kind": "repository",
        "repository": "Moon/Mind",
        "branch": "release",
        "accessMode": "anonymous",
    }
}


@pytest.mark.parametrize("update_name", ["RequestRerun"])
@pytest.mark.parametrize(
    ("workspace", "expected_spec"),
    [
        (_ANONYMOUS_WORKSPACE, _ANONYMOUS_WORKSPACE),
        # A stated null clears the recorded source instead of inheriting it.
        (None, None),
    ],
)
def test_edit_and_rerun_readmit_the_stated_workspace_source(
    update_name: str,
    workspace: dict[str, Any] | None,
    expected_spec: dict[str, Any] | None,
) -> None:
    """MoonLadderStudios/MoonMind#2619: edit/rerun reuse Create's admission."""
    for test_client, service in _client_with_service():
        record = _build_execution_record(has_workflow_input_snapshot=False)
        record.parameters = {
            "repository": "Moon/Mind",
            "workspaceSpec": copy.deepcopy(_ANONYMOUS_WORKSPACE),
            "workflow": dict(_NO_PUBLISH_TASK),
        }
        service.describe_execution.return_value = record
        service.update_execution.return_value = {
            "accepted": True,
            "applied": "next_safe_point",
            "message": "Accepted.",
        }

        response = test_client.post(
            "/api/executions/mm:wf-1/update",
            json={
                "updateName": update_name,
                "parametersPatch": {
                    "repository": "Moon/Mind",
                    "workspace": copy.deepcopy(workspace),
                    "publishMode": "none",
                    "workflow": dict(_NO_PUBLISH_TASK),
                },
            },
        )

        assert response.status_code == 200, response.json()
        patch = service.update_execution.await_args.kwargs["parameters_patch"]
        assert patch["workspaceSpec"] == expected_spec


@pytest.mark.parametrize(
    ("patch", "message"),
    [
        (
            {
                "repository": {
                    "provider": "git",
                    "connectionRef": "repository-connection:git-default",
                    "repository": {"name": "Moon/Mind"},
                    "branch": {"name": "main"},
                },
                "workspace": {
                    "workspaceSource": {"kind": "repository", "accessMode": "anonymous"}
                },
                "workflow": dict(_NO_PUBLISH_TASK),
            },
            "anonymous access reads a selected repository without a connectionRef",
        ),
        (
            {
                "repository": "Moon/Mind",
                "workspace": copy.deepcopy(_ANONYMOUS_WORKSPACE),
                "publishMode": "pr",
                "workflow": {"instructions": "Summarize.", "publish": {"mode": "pr"}},
            },
            "anonymous workspace source cannot publish",
        ),
    ],
)
def test_edit_rejects_a_workspace_source_create_would_reject(
    patch: dict[str, Any], message: str
) -> None:
    for test_client, service in _client_with_service():
        record = _build_execution_record(has_workflow_input_snapshot=False)
        service.describe_execution.return_value = record

        response = test_client.post(
            "/api/executions/mm:wf-1/update",
            json={"updateName": "RequestRerun", "parametersPatch": patch},
        )

        assert response.status_code == 422, response.json()
        assert message in response.json()["detail"]["message"]
        service.update_execution.assert_not_awaited()


@pytest.mark.parametrize("update_name", ["RequestRerun"])
@pytest.mark.parametrize(
    ("patch", "message"),
    [
        # The patch omits publication, so the recorded PR mode would survive
        # the shallow merge.
        (
            {"workspace": copy.deepcopy(_ANONYMOUS_WORKSPACE)},
            "anonymous workspace source cannot publish",
        ),
        # A derived workspaceSpec is admitted like an authored workspace.
        (
            {"workspaceSpec": copy.deepcopy(_ANONYMOUS_WORKSPACE)},
            "anonymous workspace source cannot publish",
        ),
        (
            {"workspaceSpec": {"workspacePath": "/srv/host/checkout"}},
            "payload.workspace is invalid",
        ),
    ],
)
def test_edit_admits_the_source_against_the_merged_parameters(
    update_name: str, patch: dict[str, Any], message: str
) -> None:
    for test_client, service in _client_with_service():
        record = _build_execution_record(has_workflow_input_snapshot=False)
        record.parameters = {
            "repository": "Moon/Mind",
            "publishMode": "pr",
            "workflow": {"instructions": "Summarize.", "publish": {"mode": "pr"}},
        }
        service.describe_execution.return_value = record

        response = test_client.post(
            "/api/executions/mm:wf-1/update",
            json={"updateName": update_name, "parametersPatch": patch},
        )

        assert response.status_code == 422, response.json()
        assert message in response.json()["detail"]["message"]
        service.update_execution.assert_not_awaited()


@pytest.mark.parametrize("update_name", ["RequestRerun"])
@pytest.mark.parametrize(
    ("recorded_runtime", "patch_runtime"),
    [
        # The edit selects the runtime the source cannot run on.
        ({}, {"targetRuntime": "claude_code"}),
        # The edit keeps the recorded runtime, which Create would also reject.
        ({"targetRuntime": "claude"}, {}),
        # The edit selects the runtime only through the nested workflow mode,
        # which the workflow applies over the recorded top-level runtime.
        (
            {"targetRuntime": "codex_cli"},
            {"workflow": {**_NO_PUBLISH_TASK, "runtime": {"mode": "claude_code"}}},
        ),
    ],
)
def test_edit_and_rerun_apply_creates_source_runtime_check(
    update_name: str,
    recorded_runtime: dict[str, Any],
    patch_runtime: dict[str, Any],
) -> None:
    for test_client, service in _client_with_service():
        record = _build_execution_record(has_workflow_input_snapshot=False)
        record.parameters = {
            "repository": "Moon/Mind",
            "workflow": dict(_NO_PUBLISH_TASK),
            **recorded_runtime,
        }
        service.describe_execution.return_value = record

        response = test_client.post(
            "/api/executions/mm:wf-1/update",
            json={
                "updateName": update_name,
                "parametersPatch": {
                    "repository": "Moon/Mind",
                    "workspace": copy.deepcopy(_ANONYMOUS_WORKSPACE),
                    "publishMode": "none",
                    "workflow": dict(_NO_PUBLISH_TASK),
                    **patch_runtime,
                },
            },
        )

        assert response.status_code == 422, response.json()
        assert (
            "workspace source 'repository' is not supported on runtime "
            "'claude_code'" in response.json()["detail"]["message"]
        )
        service.update_execution.assert_not_awaited()


@pytest.mark.parametrize("update_name", ["RequestRerun"])
def test_edit_admits_a_source_against_the_recorded_repository(
    update_name: str,
) -> None:
    """A workspace-only patch names its repository through the merged record."""
    workspace = {"workspaceSource": {"kind": "repository", "accessMode": "anonymous"}}
    for test_client, service in _client_with_service():
        record = _build_execution_record(has_workflow_input_snapshot=False)
        record.parameters = {
            "repository": "Moon/Mind",
            "workflow": dict(_NO_PUBLISH_TASK),
        }
        service.describe_execution.return_value = record
        service.update_execution.return_value = {
            "accepted": True,
            "applied": "next_safe_point",
            "message": "Accepted.",
        }

        response = test_client.post(
            "/api/executions/mm:wf-1/update",
            json={
                "updateName": update_name,
                "parametersPatch": {
                    "workspace": copy.deepcopy(workspace),
                    "publishMode": "none",
                },
            },
        )

        assert response.status_code == 200, response.json()
        patch = service.update_execution.await_args.kwargs["parameters_patch"]
        assert patch["workspaceSpec"] == workspace
        assert "repository" not in patch


@pytest.mark.parametrize(
    ("submitted", "message"),
    [
        (
            {
                "repository": {
                    "provider": "git",
                    "connectionRef": "repository-connection:git-default",
                    "repository": {"name": "Moon/Mind"},
                    "branch": {"name": "main"},
                },
                "workspace": {
                    "workspaceSource": {
                        "kind": "repository",
                        "accessMode": "anonymous",
                    }
                },
            },
            "anonymous",
        ),
        (
            {
                "repository": "Moon/Mind",
                "workspace": {
                    "workspaceSource": {
                        "kind": "repository",
                        "accessMode": "anonymous",
                        "connectionRef": "repository-connection:git-default",
                    }
                },
            },
            "anonymous",
        ),
        (
            {
                "repository": "Moon/Mind",
                "workspace": {
                    "workspaceSource": {"kind": "repository", "accessMode": "public"}
                },
            },
            "accessMode",
        ),
        (
            {
                "repository": "Moon/Mind",
                "workspace": {"workspaceSource": {"kind": "scratch"}},
            },
            "payload.repository",
        ),
        (
            {
                "repository": "Moon/Mind",
                "workspace": {
                    "workspaceSource": {
                        "kind": "repository",
                        "repository": "Other/Repo",
                    }
                },
            },
            "payload.repository",
        ),
        (
            {"workspace": {"workspaceSource": {"kind": "repository"}}},
            "repository",
        ),
        (
            {
                "workspace": {
                    "workspaceSource": {
                        "kind": "artifact",
                        "artifactRef": "artifact://saved-output",
                    }
                }
            },
            "digest",
        ),
        ({"workspace": {"workspacePath": "/tmp/elsewhere"}}, "workspacePath"),
        (
            {
                "workspace": {
                    "workspaceSource": {
                        "kind": "repository",
                        "repository": "Moon/Mind",
                        "accessMode": "explicit",
                    }
                }
            },
            "explicit access requires a connectionRef",
        ),
        (
            {
                "workspace": {
                    "workspaceSource": {
                        "kind": "repository",
                        "repository": "Moon/Mind",
                        "accessMode": "routed",
                        "connectionRef": "repository-connection:work",
                    }
                }
            },
            "routed access",
        ),
        (
            {
                "repository": {
                    "provider": "git",
                    "repository": {"name": "Moon/Mind"},
                    "branch": {"name": "main"},
                },
                "workspace": {
                    "workspaceSource": {"kind": "repository", "branch": "feature"}
                },
            },
            "branch",
        ),
        ({"workspace": "scratch"}, "payload.workspace"),
    ],
)
def test_create_execution_rejects_invalid_workspace_source_before_scheduling(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
    submitted: dict[str, Any],
    message: str,
) -> None:
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()

    response = test_client.post(
        "/api/executions",
        json={
            "type": "task",
            "payload": {
                "targetRuntime": "codex",
                "task": dict(_NO_PUBLISH_TASK),
                **submitted,
            },
        },
    )

    assert response.status_code == 422, response.json()
    assert message in response.json()["detail"]["message"]
    service.create_execution.assert_not_awaited()


def test_create_execution_rejects_publication_from_anonymous_source(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()

    response = test_client.post(
        "/api/executions",
        json={
            "type": "task",
            "payload": {
                "targetRuntime": "codex",
                "repository": "Moon/Mind",
                "task": {"instructions": "Fix it.", "publish": {"mode": "pr"}},
                "workspace": {
                    "workspaceSource": {
                        "kind": "repository",
                        "accessMode": "anonymous",
                    }
                },
            },
        },
    )

    assert response.status_code == 422, response.json()
    assert "anonymous" in response.json()["detail"]["message"]
    service.create_execution.assert_not_awaited()


def test_create_execution_checks_workspace_source_against_selected_runtime(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()

    response = test_client.post(
        "/api/executions",
        json={
            "type": "task",
            "payload": {
                "targetRuntime": "codex",
                "task": dict(_NO_PUBLISH_TASK),
                "workspace": {
                    "workspaceSource": {
                        "kind": "artifact",
                        "artifactRef": "artifact://saved-output",
                        "artifactDigest": "sha256:" + "a" * 64,
                    }
                },
            },
        },
    )

    assert response.status_code == 422, response.json()
    assert "codex_cli" in response.json()["detail"]["message"]
    service.create_execution.assert_not_awaited()


def test_create_execution_admits_issue_authority_from_workspace_repository(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "targetRuntime": "codex",
                "workflow": {
                    "instructions": "Implement the selected GitHub issue.",
                    "publish": {"mode": "none"},
                    "inputs": {
                        "github_issue": {
                            "repository": "MoonLadderStudios/Tactics",
                            "number": 2490,
                        }
                    },
                },
                "workspace": {
                    "workspaceSource": {
                        "kind": "repository",
                        "repository": "MoonLadderStudios/Tactics",
                    }
                },
            },
        },
    )

    assert response.status_code == 201, response.json()
    parameters = service.create_execution.await_args.kwargs["initial_parameters"]
    assert parameters["repository"] == "MoonLadderStudios/Tactics"


def test_recurring_schedule_target_carries_admitted_workspace_source(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, _service, _user = client
    test_client.app.dependency_overrides[get_async_session] = _empty_session_override
    workspace = {
        "workspaceSource": {
            "kind": "repository",
            "repository": "Moon/Mind",
            "accessMode": "anonymous",
        }
    }

    with patch(
        "api_service.services.recurring_workflows_service.RecurringWorkflowsService"
    ) as service_cls:
        service = service_cls.return_value
        service.create_definition = AsyncMock(
            return_value=SimpleNamespace(
                id=uuid4(),
                name="Nightly read",
                cron="0 * * * *",
                timezone="UTC",
                next_run_at=datetime.now(UTC) + timedelta(hours=1),
            )
        )

        response = test_client.post(
            "/api/executions",
            json={
                "type": "task",
                "payload": {
                    "targetRuntime": "codex",
                    "schedule": {"mode": "recurring", "cron": "0 * * * *"},
                    "task": dict(_NO_PUBLISH_TASK),
                    "workspace": copy.deepcopy(workspace),
                },
            },
        )

    assert response.status_code == 201, response.json()
    stored = service.create_definition.await_args.kwargs["target"]["initialParameters"]
    assert stored["workspaceSpec"] == workspace
    assert stored["repository"] == "Moon/Mind"


@pytest.mark.parametrize(
    "repository_payload",
    [
        "MoonLadderStudios/MoonMind",
        {
            "provider": "git",
            "connectionRef": "repository-connection:git-default",
            "repository": {"name": "MoonLadderStudios/MoonMind"},
            "branch": {"name": "main"},
        },
    ],
)
@pytest.mark.parametrize(
    "issue_authority",
    [
        {
            "inputs": {
                "github_issue": {
                    "repository": "MoonLadderStudios/Tactics",
                    "number": 2490,
                }
            }
        },
        {
            "appliedStepTemplates": [
                {
                    "slug": "github-issue-implement",
                    "inputs": {
                        "github_issue": {
                            "repository": "MoonLadderStudios/Tactics",
                            "number": 2490,
                        }
                    },
                }
            ]
        },
        {
            "steps": [
                {
                    "type": "tool",
                    "tool": {
                        "id": "github.load_issue_preset_brief",
                        "inputs": {
                            "github_issue": {
                                "repository": "MoonLadderStudios/Tactics",
                                "number": 2490,
                            }
                        },
                    },
                }
            ]
        },
        {
            "steps": [
                {
                    "type": "skill",
                    "skill": {
                        "id": "github-issue-verify",
                        "args": {
                            "github_issue": {
                                "repository": "MoonLadderStudios/Tactics",
                                "number": 2490,
                            }
                        },
                    },
                }
            ]
        },
    ],
)
def test_create_execution_rejects_github_issue_repository_mismatch(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
    repository_payload: object,
    issue_authority: dict[str, Any],
) -> None:
    test_client, service, _user = client

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "repository": repository_payload,
                "targetRuntime": "omnigent",
                "workflow": {
                    "instructions": "Implement the selected GitHub issue.",
                    **issue_authority,
                },
            },
        },
    )

    assert response.status_code == 422
    message = response.json()["detail"]["message"]
    assert "MoonLadderStudios/MoonMind" in message
    assert "MoonLadderStudios/Tactics" in message
    assert "does not match the GitHub issue repository" in message
    service.create_execution.assert_not_awaited()


@pytest.mark.parametrize(
    "repository_payload",
    [
        "MoonLadderStudios/Tactics",
        {
            "provider": "git",
            "connectionRef": "repository-connection:git-default",
            "repository": {
                "name": "https://github.com/MoonLadderStudios/Tactics"
            },
            "branch": {"name": "main"},
        },
        {
            "provider": "git",
            "connectionRef": "repository-connection:git-default",
            "repository": {
                "name": "git@github.com:MoonLadderStudios/Tactics.git"
            },
            "branch": {"name": "main"},
        },
    ],
)
def test_create_execution_accepts_matching_github_issue_repository(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
    repository_payload: object,
) -> None:
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "repository": repository_payload,
                "targetRuntime": "codex",
                "workflow": {
                    "instructions": "Implement the selected GitHub issue.",
                    "inputs": {
                        "github_issue": {
                            "repository": "MoonLadderStudios/Tactics",
                            "number": 2490,
                        }
                    },
                    "appliedStepTemplates": [
                        {
                            "slug": "github-issue-implement",
                            "inputs": {
                                "github_issue": {
                                    "repository": "moonladderstudios/tactics",
                                    "number": 2490,
                                }
                            },
                        }
                    ],
                },
            },
        },
    )

    assert response.status_code == 201, response.json()
    service.create_execution.assert_awaited_once()


@pytest.mark.parametrize(
    "connection_ref",
    ["repository-connection:git-default", "repository-connection:operator-choice"],
)
@pytest.mark.parametrize(
    "branch",
    [
        "release/operator-choice",
        "refs/heads/release/operator-choice",
        "refs/tags/release-v1",
    ],
)
def test_create_execution_keeps_explicit_repository_branch_and_connection(
    client,
    connection_ref,
    branch,
):
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()
    repository_target = {
        "provider": "git",
        "connectionRef": connection_ref,
        "repository": {"name": "MoonLadderStudios/Tactics"},
        "branch": {"name": branch},
    }
    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "repository": repository_target,
                "targetRuntime": "codex",
                "workflow": {
                    "instructions": "Implement the selected issue.",
                    "inputs": {
                        "github_issue": {
                            "repository": "MoonLadderStudios/Tactics",
                            "number": 2490,
                        }
                    },
                },
            },
        },
    )
    assert response.status_code == 201, response.json()
    parameters = service.create_execution.await_args.kwargs["initial_parameters"]
    assert parameters["repository"] == repository_target
    assert executions_module.authored_repository_access(parameters) == (
        connection_ref,
        False,
    )


@pytest.mark.parametrize(
    "branch, target_patch, issue_number",
    [
        ("https://github.com/MoonLadderStudios/Tactics/issues/2490", {}, 2490),
        ("https://github.com/MoonLadderStudios/Tactics/issues/2491", {}, 2490),
        ("https://github.com/other/repo/issues/2490", {}, 2490),
        ("https://example.com/unrelated", {}, 2490),
        ("git@github.com:MoonLadderStudios/Tactics.git", {}, 2490),
        ("operator@git.example.com:group/repository.git", {}, 2490),
        ("git.example.com:group/repository.git", {}, 2490),
        ("ssh://git@git.example.com/group/repository.git", {}, 2490),
        ("//git.example.com/group/repository.git", {}, 2490),
        ("https://github.com/MoonLadderStudios/Tactics/issues/2490?x=1", {}, 2490),
        ("https://github.com/MoonLadderStudios/Tactics/issues/2490", {}, None),
        (
            "https://github.com/MoonLadderStudios/Tactics/issues/2490",
            {"connectionRef": "repository-connection:explicit"},
            2490,
        ),
        (
            "https://github.com/MoonLadderStudios/Tactics/issues/2490",
            {"revision": {"kind": "git_commit", "commitSha": "abcdef012345"}},
            2490,
        ),
    ],
)
def test_create_execution_rejects_ambiguous_url_branch(
    client,
    branch,
    target_patch,
    issue_number,
):
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()
    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "repository": {
                    "provider": "git",
                    "repository": {"name": "MoonLadderStudios/Tactics"},
                    "branch": {"name": branch},
                    **target_patch,
                },
                "targetRuntime": "codex",
                "workflow": {
                    "instructions": "Implement the selected issue.",
                    "inputs": {
                        "github_issue": {
                            "repository": "MoonLadderStudios/Tactics",
                            "number": issue_number,
                        }
                    },
                },
            },
        },
    )
    assert response.status_code == 422, response.json()
    assert "branch must be a branch name" in response.json()["detail"]["message"]
    service.create_execution.assert_not_awaited()


def test_rerun_workspace_readmission_rejects_issue_url_branch():
    repository = "MoonLadderStudios/Tactics"
    with pytest.raises(HTTPException) as raised:
        executions_module._readmit_edited_workspace_source(
            {"workspace": None},
            recorded_parameters={
                "repository": {
                    "provider": "git",
                    "repository": {"name": repository},
                    "branch": {"name": f"https://github.com/{repository}/issues/2490"},
                },
            },
            workflow_id="mm:readmission",
        )
    assert "branch must be a branch name" in raised.value.detail["message"]


def test_create_execution_requires_repository_for_github_issue_authority(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "targetRuntime": "omnigent",
                "workflow": {
                    "instructions": "Implement the selected GitHub issue.",
                    "inputs": {
                        "github_issue": {
                            "repository": "MoonLadderStudios/Tactics",
                            "number": 2490,
                        }
                    },
                },
            },
        },
    )

    assert response.status_code == 422
    assert "payload.repository is required" in response.json()["detail"]["message"]
    service.create_execution.assert_not_awaited()


def test_create_task_shaped_execution_rejects_malformed_repository_target(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "repository": {"owner": "Moon", "name": "Mind"},
                "targetRuntime": "codex",
                "workflow": {"instructions": "Run task."},
            },
        },
    )

    assert response.status_code == 422
    assert response.json()["detail"]["message"].startswith(
        "payload.repository is invalid: REPOSITORY_TARGET_INVALID:"
    )
    service.create_execution.assert_not_awaited()


@pytest.mark.parametrize("publish_mode", ["branch", "pr"])
@pytest.mark.parametrize("recurring", [False, True])
def test_create_execution_rejects_publishing_from_repository_revision(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
    recurring: bool,
    publish_mode: str,
) -> None:
    test_client, service, _user = client
    payload: dict[str, Any] = {
        "repository": {
            "provider": "git",
            "connectionRef": "repository-connection:git-default",
            "repository": {"name": "Moon/Mind"},
            "branch": {"name": "main"},
            "revision": {"kind": "git_commit", "commitSha": "abcdef012345"},
        },
        "targetRuntime": "codex",
        "workflow": {
            "instructions": "Mutate an immutable revision.",
            "publish": {"mode": publish_mode},
        },
    }
    if recurring:
        payload["schedule"] = {
            "mode": "recurring",
            "cron": "0 1 * * *",
            "timezone": "UTC",
        }

    response = test_client.post(
        "/api/executions",
        json={"type": "workflow", "payload": payload},
    )

    assert response.status_code == 422
    assert "repository.revision" in response.json()["detail"]["message"]
    service.create_execution.assert_not_awaited()


@pytest.mark.parametrize("field", ["repository", "branch"])
def test_create_execution_rejects_whitespace_only_repository_identity(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
    field: str,
) -> None:
    test_client, service, _user = client
    repository_target = {
        "provider": "git",
        "connectionRef": "repository-connection:git-default",
        "repository": {"name": "Moon/Mind"},
        "branch": {"name": "main"},
    }
    repository_target[field] = {"name": "   "}

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "repository": repository_target,
                "workflow": {"instructions": "Reject blank identity."},
            },
        },
    )

    assert response.status_code == 422
    assert "REPOSITORY_TARGET_INVALID" in response.json()["detail"]["message"]
    service.create_execution.assert_not_awaited()


def test_create_execution_rejects_structured_repository_with_legacy_git(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "repository": {
                    "provider": "git",
                    "connectionRef": "repository-connection:git-default",
                    "repository": {"name": "Moon/Mind"},
                    "branch": {"name": "main"},
                },
                "workflow": {
                    "instructions": "Run conflicting branch authority.",
                    "git": {"branch": "other"},
                },
            },
        },
    )

    assert response.status_code == 422
    assert "workflow.git" in response.json()["detail"]["message"]
    service.create_execution.assert_not_awaited()


@pytest.mark.parametrize("skill_name", ["batch-pr-resolver", "pr-resolver"])
def test_create_execution_rejects_github_resolver_skills_for_lore(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
    skill_name: str,
) -> None:
    test_client, service, _user = client

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "repository": {
                    "provider": "lore",
                    "connectionRef": "repository-connection:tactics",
                    "repository": {"name": "Tactics"},
                    "branch": {"name": "main"},
                },
                "workflow": {
                    "instructions": "Resolve GitHub PRs against Lore.",
                    "skill": {"name": skill_name},
                    "publish": {"mode": "none"},
                },
            },
        },
    )

    assert response.status_code == 422
    assert "GitHub-only Skills" in response.json()["detail"]["message"]
    service.create_execution.assert_not_awaited()


def test_create_execution_rejects_nested_repository_target(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "workflow": {
                    "instructions": "Bypass top-level repository authority.",
                    "repository": {
                        "repository": {"name": "Moon/Mind"},
                    },
                },
            },
        },
    )

    assert response.status_code == 422
    assert "use payload.repository" in response.json()["detail"]["message"]
    service.create_execution.assert_not_awaited()

def test_create_task_shaped_execution_rejects_attachment_declared_for_multiple_targets(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    test_client, service, _user = client
    monkeypatch.setattr(settings.workflow, "agent_job_attachment_enabled", True)
    service.create_execution.return_value = _build_execution_record()
    test_client.app.dependency_overrides[get_async_session] = lambda: _artifact_session(
        [
            SimpleNamespace(
                artifact_id="art_01MM627DUPLICATE00000000",
                status=TemporalArtifactStatus.COMPLETE,
                content_type="image/png",
                size_bytes=10,
            )
        ]
    )

    attachment = {
        "artifactId": "art_01MM627DUPLICATE00000000",
        "filename": "same.png",
        "contentType": "image/png",
        "sizeBytes": 10,
    }
    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "repository": "Moon/Mind",
                "targetRuntime": "codex",
                "workflow": {
                    "instructions": "Run task.",
                    "inputAttachments": [attachment],
                    "steps": [
                        {
                            "id": "step-1",
                            "instructions": "Run step.",
                            "inputAttachments": [attachment],
                        }
                    ],
                },
            },
        },
    )

    assert response.status_code == 422
    assert "declared more than once" in response.json()["detail"]["message"]
    service.create_execution.assert_not_awaited()


def test_create_task_shaped_execution_rejects_duplicate_attachment_declaration_for_same_target(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    test_client, service, _user = client
    monkeypatch.setattr(settings.workflow, "agent_job_attachment_enabled", True)
    service.create_execution.return_value = _build_execution_record()
    test_client.app.dependency_overrides[get_async_session] = lambda: _artifact_session(
        [
            SimpleNamespace(
                artifact_id="art_01MM627DUPLICATE00000001",
                status=TemporalArtifactStatus.COMPLETE,
                content_type="image/png",
                size_bytes=10,
            )
        ]
    )

    attachment = {
        "artifactId": "art_01MM627DUPLICATE00000001",
        "filename": "same.png",
        "contentType": "image/png",
        "sizeBytes": 10,
    }
    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "repository": "Moon/Mind",
                "targetRuntime": "codex",
                "workflow": {
                    "instructions": "Run task.",
                    "inputAttachments": [attachment, attachment],
                },
            },
        },
    )

    assert response.status_code == 422
    assert "declared more than once" in response.json()["detail"]["message"]
    service.create_execution.assert_not_awaited()


@pytest.mark.parametrize(
    ("artifact_status", "message_fragment"),
    [
        (TemporalArtifactStatus.PENDING_UPLOAD, "pending_upload"),
        (TemporalArtifactStatus.FAILED, "failed"),
        (TemporalArtifactStatus.DELETED, "deleted"),
    ],
)
def test_create_task_shaped_execution_rejects_unfinalized_input_attachment_refs(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
    monkeypatch: pytest.MonkeyPatch,
    artifact_status: TemporalArtifactStatus,
    message_fragment: str,
) -> None:
    """MM-628: binary input refs must be finalized before execution creation."""

    test_client, service, _user = client
    monkeypatch.setattr(settings.workflow, "agent_job_attachment_enabled", True)
    artifact_id = f"art_01MM628{artifact_status.value.upper():0<18}"[:30]
    test_client.app.dependency_overrides[get_async_session] = lambda: _artifact_session(
        [
            SimpleNamespace(
                artifact_id=artifact_id,
                status=artifact_status,
                content_type="image/png",
                size_bytes=10,
                created_by_principal=str(_user.id),
            )
        ]
    )

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "repository": "Moon/Mind",
                "targetRuntime": "codex",
                "workflow": {
                    "instructions": "Review binary input.",
                    "inputAttachments": [
                        {
                            "artifactId": artifact_id,
                            "filename": "input.png",
                            "contentType": "image/png",
                            "sizeBytes": 10,
                        }
                    ],
                },
            },
        },
    )

    assert response.status_code == 422
    assert message_fragment in response.json()["detail"]["message"]
    service.create_execution.assert_not_awaited()


def test_create_task_shaped_execution_rejects_missing_input_attachment_artifact(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    test_client, service, _user = client
    monkeypatch.setattr(settings.workflow, "agent_job_attachment_enabled", True)
    test_client.app.dependency_overrides[get_async_session] = lambda: _artifact_session([])

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "repository": "Moon/Mind",
                "targetRuntime": "codex",
                "workflow": {
                    "instructions": "Review binary input.",
                    "inputAttachments": [
                        {
                            "artifactId": "art_01MM628MISSING000000000",
                            "filename": "input.png",
                            "contentType": "image/png",
                            "sizeBytes": 10,
                        }
                    ],
                },
            },
        },
    )

    assert response.status_code == 422
    assert "was not found" in response.json()["detail"]["message"]
    service.create_execution.assert_not_awaited()


def test_create_task_shaped_execution_rejects_other_users_completed_input_attachment_ref(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MM-628: another user's completed artifact cannot be attached to a new execution."""

    test_client, service, user = client
    monkeypatch.setenv("AUTH_PROVIDER", "oidc")
    monkeypatch.setattr(settings.workflow, "agent_job_attachment_enabled", True)
    service.create_execution.return_value = _build_execution_record()
    artifact_id = "art_01MM628WRONGOWNER0000000"
    test_client.app.dependency_overrides[get_async_session] = lambda: _artifact_session(
        [
            _completed_attachment_artifact(
                artifact_id,
                created_by_principal=f"other-{user.id}",
            )
        ]
    )

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "repository": "Moon/Mind",
                "targetRuntime": "codex",
                "workflow": {
                    "instructions": "Review binary input.",
                    "inputAttachments": [
                        {
                            "artifactId": artifact_id,
                            "filename": "input.png",
                            "contentType": "image/png",
                            "sizeBytes": 10,
                        }
                    ],
                },
            },
        },
    )

    assert response.status_code == 422
    assert "not authorized" in response.json()["detail"]["message"]
    service.create_execution.assert_not_awaited()


def test_create_task_shaped_execution_rejects_service_owned_attachment_for_user(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MM-628: service ownership does not make an artifact attachable by any user."""

    test_client, service, _user = client
    monkeypatch.setenv("AUTH_PROVIDER", "oidc")
    monkeypatch.setattr(settings.workflow, "agent_job_attachment_enabled", True)
    artifact_id = "art_01MM628SERVICEOWNER0000"
    test_client.app.dependency_overrides[get_async_session] = lambda: _artifact_session(
        [
            _completed_attachment_artifact(
                artifact_id,
                created_by_principal="service:artifact-generator",
            )
        ]
    )

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "repository": "Moon/Mind",
                "targetRuntime": "codex",
                "workflow": {
                    "instructions": "Review binary input.",
                    "inputAttachments": [
                        {
                            "artifactId": artifact_id,
                            "filename": "input.png",
                            "contentType": "image/png",
                            "sizeBytes": 10,
                        }
                    ],
                },
            },
        },
    )

    assert response.status_code == 422
    assert "not authorized" in response.json()["detail"]["message"]
    service.create_execution.assert_not_awaited()


def test_create_task_shaped_execution_rejects_embedded_attachment_data(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    """MM-367: workflow-shaped submit rejects inline image payloads in refs."""

    test_client, service, _user = client

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "repository": "Moon/Mind",
                "targetRuntime": "codex",
                "workflow": {
                    "instructions": "Inspect submitted screenshot.",
                    "inputAttachments": [
                        {
                            "artifactId": "art_01INLINEINPUT0000000000",
                            "filename": "inline.png",
                            "contentType": "image/png",
                            "sizeBytes": 10,
                            "dataUrl": "data:image/png;base64,AAAA",
                        }
                    ],
                },
            },
        },
    )

    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "invalid_execution_request"
    assert "unsupported fields" in response.json()["detail"]["message"]
    service.create_execution.assert_not_awaited()

def test_create_task_shaped_execution_derives_pr_resolver_title_from_tool_inputs(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "workflow": {
                    "runtime": {"mode": "claude_code"},
                    "tool": {
                        "type": "skill",
                        "name": "PR-Resolver",
                        "inputs": {"startingBranch": "feature/from-tool-inputs"},
                    },
                }
            },
        },
    )

    assert response.status_code == 201
    called_kwargs = service.create_execution.await_args.kwargs
    assert called_kwargs["title"] == "PR Resolver: feature/from-tool-inputs"
    initial_parameters = called_kwargs["initial_parameters"]
    assert initial_parameters["workflow"]["title"] == "PR Resolver: feature/from-tool-inputs"

def test_create_task_shaped_execution_once_schedule_sets_start_delay(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client
    scheduled_for = datetime.now(UTC) + timedelta(minutes=5)
    record = _build_execution_record(state=MoonMindWorkflowState.SCHEDULED)
    record.scheduled_for = scheduled_for
    service.create_execution.return_value = record

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "schedule": {
                    "mode": "once",
                    "scheduledFor": scheduled_for.isoformat(),
                },
                "workflow": {
                    "instructions": "Run this later",
                },
            },
        },
    )

    assert response.status_code == 201
    called_kwargs = service.create_execution.await_args.kwargs
    assert called_kwargs["scheduled_for"] == scheduled_for
    start_delay = called_kwargs["start_delay"]
    assert start_delay is not None
    assert 200 <= start_delay.total_seconds() <= 300
    assert response.json()["scheduledFor"] is not None

def test_create_task_shaped_recurring_schedule_preserves_runtime_selection(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, _service, _user = client
    test_client.app.dependency_overrides[get_async_session] = _empty_session_override
    next_run_at = datetime.now(UTC) + timedelta(hours=1)

    with patch(
        "api_service.services.recurring_workflows_service.RecurringWorkflowsService"
    ) as service_cls:
        service = service_cls.return_value
        service.create_definition = AsyncMock(
            return_value=SimpleNamespace(
                id=uuid4(),
                name="Dependabot schedule",
                cron="0 * * * *",
                timezone="UTC",
                next_run_at=next_run_at,
            )
        )

        response = test_client.post(
            "/api/executions",
            json={
                "type": "workflow",
                "payload": {
                    "targetRuntime": "codex",
                    "providerProfile": "codex-profile",
                    "schedule": {
                        "mode": "recurring",
                        "cron": "0 * * * *",
                    },
                    "workflow": {
                        "instructions": "Resolve Dependabot PRs.",
                        "skill": {"name": "batch-dependabot-resolver"},
                        "runtime": {
                            "mode": "codex",
                            "model": "gpt-5.3-codex-spark",
                            "effort": "xhigh",
                            "profileId": "   ",
                        },
                    },
                },
            },
        )

    assert response.status_code == 201, response.json()
    target = service.create_definition.await_args.kwargs["target"]
    stored_payload = target["initialParameters"]
    stored_runtime = stored_payload["workflow"]["runtime"]

    assert stored_payload["targetRuntime"] == "codex_cli"
    assert stored_payload["model"] == "gpt-5.3-codex-spark"
    assert stored_payload["requestedModel"] == "gpt-5.3-codex-spark"
    assert stored_payload["modelSource"] == "task_override"
    assert stored_payload["effort"] == "xhigh"
    assert stored_payload["profileId"] == "codex-profile"
    assert stored_runtime["mode"] == "codex_cli"
    assert stored_runtime["model"] == "gpt-5.3-codex-spark"
    assert stored_runtime["effort"] == "xhigh"
    assert stored_runtime["profileId"] == "codex-profile"
    assert stored_runtime["providerProfile"] == "codex-profile"


def test_create_task_shaped_recurring_schedule_rejects_invalid_step_runtime_tier(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, _service, _user = client
    test_client.app.dependency_overrides[get_async_session] = _empty_session_override

    with patch(
        "api_service.services.recurring_workflows_service.RecurringWorkflowsService"
    ) as service_cls:
        service = service_cls.return_value
        service.create_definition = AsyncMock()

        response = test_client.post(
            "/api/executions",
            json={
                "type": "workflow",
                "payload": {
                    "targetRuntime": "codex",
                    "schedule": {
                        "mode": "recurring",
                        "cron": "0 * * * *",
                    },
                    "workflow": {
                        "instructions": "Resolve Dependabot PRs.",
                        "runtime": {"mode": "codex"},
                        "steps": [
                            {
                                "id": "bad-tier",
                                "instructions": "Run invalid tier.",
                                "runtime": {"modelTier": "2"},
                            }
                        ],
                    },
                },
            },
        )

    assert response.status_code == 422
    assert "payload.workflow.steps[0].runtime.modelTier" in response.json()["detail"]["message"]
    service.create_definition.assert_not_awaited()


def test_create_task_shaped_recurring_schedule_passes_metadata_and_response(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
    caller_runtime_profile_session: SimpleNamespace,
) -> None:
    test_client, _service, _user = client
    test_client.app.dependency_overrides[get_async_session] = (
        lambda: caller_runtime_profile_session
    )
    definition_id = uuid4()
    next_run_at = datetime.now(UTC) + timedelta(hours=1)
    policy = {"overlap": {"mode": "skip"}}

    with patch(
        "api_service.services.recurring_workflows_service.RecurringWorkflowsService"
    ) as service_cls:
        service = service_cls.return_value
        service.create_definition = AsyncMock(
            return_value=SimpleNamespace(
                id=definition_id,
                name="Nightly workflow",
                cron="0 2 * * *",
                timezone="America/New_York",
                next_run_at=next_run_at,
            )
        )

        response = test_client.post(
            "/api/executions",
            json={
                "type": "workflow",
                "payload": {
                    "schedule": {
                        "mode": "recurring",
                        "name": "Nightly workflow",
                        "description": "Run overnight",
                        "enabled": False,
                        "cron": "0 2 * * *",
                        "timezone": "America/New_York",
                        "scopeType": "personal",
                        "policy": policy,
                    },
                    "workflow": {
                        "instructions": "Run this on a schedule",
                    },
                },
            },
        )

    assert response.status_code == 201, response.json()
    body = response.json()
    assert body["scheduled"] is True
    assert body["definitionId"] == str(definition_id)
    assert body["name"] == "Nightly workflow"
    assert body["cron"] == "0 2 * * *"
    assert body["timezone"] == "America/New_York"
    assert body["redirectPath"] == f"/schedules/{definition_id}"
    called_kwargs = service.create_definition.await_args.kwargs
    assert called_kwargs["description"] == "Run overnight"
    assert called_kwargs["enabled"] is False
    assert called_kwargs["scope_type"] == "personal"
    assert called_kwargs["policy"] == policy


def _keyed_recurring_request(entrypoint: str, *, instructions: str = "Do this daily."):
    schedule = {"mode": "recurring", "cron": "0 8 * * *", "name": "Daily"}
    if entrypoint == "task":
        return {
            "type": "task",
            "payload": {
                "repository": "MoonLadderStudios/MoonMind",
                "task": {
                    "instructions": instructions,
                    "idempotencyKey": "create:keyed",
                },
                "schedule": schedule,
            },
        }
    return {
        "workflowType": "MoonMind.UserWorkflow",
        "initialParameters": {"task": {"instructions": instructions}},
        "idempotencyKey": "create:keyed",
        "schedule": schedule,
    }


def _saved_schedule(definition_id=None) -> SimpleNamespace:
    return SimpleNamespace(
        id=definition_id or uuid4(),
        name="Daily",
        cron="0 8 * * *",
        timezone="UTC",
        next_run_at=datetime.now(UTC) + timedelta(hours=1),
    )


@pytest.fixture
def _resolved_recurring_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    """Profile resolution has its own coverage; these tests own request identity."""

    monkeypatch.setattr(
        "api_service.api.routers.executions._resolve_recurring_runtime_metadata",
        AsyncMock(return_value={"targetRuntime": "codex_cli"}),
    )


@pytest.mark.parametrize("entrypoint", ["task", "execution"])
def test_recurring_create_replay_returns_saved_schedule_before_defaults(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
    entrypoint: str,
) -> None:
    """MoonLadderStudios/MoonMind#5664: replay precedes default resolution."""

    test_client, service, _user = client
    test_client.app.dependency_overrides[get_async_session] = _empty_session_override
    saved = _saved_schedule()
    with (
        patch(
            "api_service.services.recurring_workflows_service.RecurringWorkflowsService"
        ) as service_cls,
        patch(
            "api_service.api.routers.executions._resolve_recurring_runtime_metadata",
            AsyncMock(side_effect=AssertionError("current defaults were resolved")),
        ),
        patch(
            "api_service.api.routers.executions.admit_assessment_parameters",
            AsyncMock(side_effect=AssertionError("admission repeated")),
        ),
    ):
        recurring = service_cls.return_value
        recurring.resume_created_definition = AsyncMock(return_value=saved)
        recurring.create_definition = AsyncMock()
        response = test_client.post(
            "/api/executions", json=_keyed_recurring_request(entrypoint)
        )

    assert response.status_code == 201, response.json()
    body = response.json()
    assert body["definitionId"] == str(saved.id)
    assert body["redirectPath"] == f"/schedules/{saved.id}"
    kwargs = recurring.resume_created_definition.await_args.kwargs
    assert kwargs["idempotency_key"] == "create:keyed"
    assert kwargs["request_digest"].startswith("sha256:")
    recurring.create_definition.assert_not_awaited()
    service.find_create_execution.assert_not_awaited()
    service.create_execution.assert_not_awaited()


@pytest.mark.parametrize("entrypoint", ["task", "execution"])
def test_recurring_create_saves_its_request_identity(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
    _resolved_recurring_runtime: None,
    entrypoint: str,
) -> None:
    test_client, _service, _user = client
    test_client.app.dependency_overrides[get_async_session] = _empty_session_override
    with patch(
        "api_service.services.recurring_workflows_service.RecurringWorkflowsService"
    ) as service_cls:
        recurring = service_cls.return_value
        recurring.resume_created_definition = AsyncMock(return_value=None)
        recurring.create_definition = AsyncMock(return_value=_saved_schedule())
        first = test_client.post(
            "/api/executions", json=_keyed_recurring_request(entrypoint)
        )
        retry = test_client.post(
            "/api/executions", json=_keyed_recurring_request(entrypoint)
        )
        changed = test_client.post(
            "/api/executions",
            json=_keyed_recurring_request(entrypoint, instructions="Do this hourly."),
        )

    assert [first.status_code, retry.status_code, changed.status_code] == [201] * 3
    saved = [call.kwargs for call in recurring.create_definition.await_args_list]
    looked_up = [
        call.kwargs for call in recurring.resume_created_definition.await_args_list
    ]
    assert [kwargs["create_idempotency_key"] for kwargs in saved] == [
        "create:keyed"
    ] * 3
    digests = [kwargs["create_request_digest"] for kwargs in saved]
    assert [kwargs["request_digest"] for kwargs in looked_up] == digests
    assert digests[0] == digests[1] != digests[2]


@pytest.mark.parametrize("replay", [True, False])
def test_recurring_create_key_reuse_with_changed_request_conflicts(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
    _resolved_recurring_runtime: None,
    replay: bool,
) -> None:
    test_client, _service, _user = client
    test_client.app.dependency_overrides[get_async_session] = _empty_session_override
    conflict = RecurringWorkflowCreateConflictError("different request")
    with patch(
        "api_service.services.recurring_workflows_service.RecurringWorkflowsService"
    ) as service_cls:
        recurring = service_cls.return_value
        recurring.resume_created_definition = AsyncMock(
            side_effect=conflict if replay else None, return_value=None
        )
        recurring.create_definition = AsyncMock(
            side_effect=None if replay else conflict
        )
        response = test_client.post(
            "/api/executions", json=_keyed_recurring_request("task")
        )

    assert response.status_code == 409, response.json()
    assert response.json()["detail"] == {
        "code": "idempotency_key_conflict",
        "message": "different request",
    }
    if replay:
        recurring.create_definition.assert_not_awaited()


@pytest.mark.parametrize("replay", [True, False])
def test_recurring_create_sync_pending_names_the_saved_schedule(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
    _resolved_recurring_runtime: None,
    replay: bool,
) -> None:
    test_client, _service, _user = client
    test_client.app.dependency_overrides[get_async_session] = _empty_session_override
    definition_id = uuid4()
    pending = RecurringScheduleSyncPendingError(
        definition_id, RuntimeError("deadline exceeded"), replayable=True
    )
    with patch(
        "api_service.services.recurring_workflows_service.RecurringWorkflowsService"
    ) as service_cls:
        recurring = service_cls.return_value
        recurring.resume_created_definition = AsyncMock(
            side_effect=pending if replay else None, return_value=None
        )
        recurring.create_definition = AsyncMock(side_effect=pending)
        response = test_client.post(
            "/api/executions", json=_keyed_recurring_request("task")
        )

    assert response.status_code == 422, response.json()
    detail = response.json()["detail"]
    assert detail["code"] == "schedule_synchronization_pending"
    assert detail["definitionId"] == str(definition_id)
    assert detail["redirectPath"] == f"/schedules/{definition_id}"
    assert "Submit the same request again" in detail["message"]


def test_recurring_create_rejects_an_unstorable_request_key(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
    _resolved_recurring_runtime: None,
) -> None:
    test_client, _service, _user = client
    test_client.app.dependency_overrides[get_async_session] = _empty_session_override
    body = _keyed_recurring_request("task")
    body["payload"]["task"]["idempotencyKey"] = "k" * 513
    with patch(
        "api_service.services.recurring_workflows_service.RecurringWorkflowsService"
    ) as service_cls:
        recurring = service_cls.return_value
        recurring.resume_created_definition = AsyncMock(return_value=None)
        recurring.create_definition = AsyncMock()
        response = test_client.post("/api/executions", json=body)

    assert response.status_code == 422, response.json()
    assert "512" in response.json()["detail"]["message"]
    recurring.create_definition.assert_not_awaited()


def test_create_recurring_schedule_accepts_snake_case_target_aliases() -> None:
    target = _build_recurring_target(
        {
            "workflow_type": "MoonMind.ManifestIngest",
            "schedule": {
                "mode": "recurring",
                "cron": "0 * * * *",
            },
            "manifest_ref": "artifact://manifest/1",
            "failure_policy": "best_effort",
            "initial_parameters": {
                "action": "plan",
                "options": {"dryRun": True},
            },
        }
    )

    assert target["workflowType"] == "MoonMind.ManifestIngest"
    assert target["manifestArtifactRef"] == "artifact://manifest/1"
    assert target["failurePolicy"] == "best_effort"
    assert target["initialParameters"] == {
        "action": "plan",
        "options": {"dryRun": True},
    }


def test_recurring_target_preserves_omnigent_selection_in_initial_parameters() -> None:
    target = _build_recurring_target(
        {
            "workflowType": "MoonMind.UserWorkflow",
            "initialParameters": {
                "workflow": {
                    "instructions": "Run nightly",
                    "runtime": {
                        "mode": "omnigent",
                        "executionProfileRef": "codex-oauth-profile",
                    },
                }
            },
            "omnigent": {
                "executionTargetRef": "on-demand-docker",
                "launchPolicyRef": "codex-on-demand@1",
            },
        },
        runtime_metadata={"targetRuntime": "omnigent"},
    )

    assert target["initialParameters"]["targetRuntime"] == "omnigent"
    assert target["initialParameters"]["omnigent"] == {
        "executionTargetRef": "on-demand-docker",
        "launchPolicyRef": "codex-on-demand@1",
    }
    assert target["initialParameters"]["workflow"]["runtime"] == {
        "mode": "omnigent",
        "executionProfileRef": "codex-oauth-profile",
    }


def test_build_recurring_target_rejects_retired_vector_in_task_path() -> None:
    """MoonLadderStudios/MoonMind#4105: task-shaped recurring targets reject retired vectors."""
    with pytest.raises(HTTPException) as excinfo:
        _build_recurring_target(
            {
                "workflowType": "MoonMind.UserWorkflow",
                "workflow": {
                    "instructions": "Run nightly",
                    "followUpRetrieval": {"enabled": True, "collections": ["repo"]},
                },
            }
        )
    assert "4105" in str(excinfo.value.detail)

    with pytest.raises(HTTPException) as excinfo:
        _build_recurring_target(
            {
                "workflowType": "MoonMind.UserWorkflow",
                "task": {
                    "instructions": "Run nightly",
                    "rag": {"collections": ["docs"]},
                },
            }
        )
    assert "4105" in str(excinfo.value.detail)


@pytest.mark.asyncio
async def test_recurring_target_persists_normalized_tier_previews() -> None:
    request_payload = {
        "targetRuntime": "codex_cli",
        "workflow": {
            "instructions": "Run nightly with normalized preview evidence.",
            "runtime": {
                "mode": "codex_cli",
                "modelTier": 1,
                "tierPreview": {
                    "profileId": "  codex-default  ",
                    "profileVersion": "  version-17  ",
                    "model": "  gpt-current  ",
                    "effort": "  high  ",
                },
            },
            "steps": [
                {
                    "id": "review",
                    "runtime": {
                        "modelTier": 2,
                        "tierPreview": {
                            "profileId": "  codex-default  ",
                            "profileVersion": "  version-17  ",
                            "model": "  gpt-review  ",
                            "effort": "  xhigh  ",
                        },
                    },
                }
            ],
        },
    }

    runtime_metadata = await _resolve_recurring_runtime_metadata(
        request_payload,
        session=None,
    )
    target = _build_recurring_target(
        request_payload,
        runtime_metadata=runtime_metadata,
    )

    stored_workflow = target["initialParameters"]["workflow"]
    assert stored_workflow["runtime"]["tierPreview"] == {
        "profileId": "codex-default",
        "profileVersion": "version-17",
        "model": "gpt-current",
        "effort": "high",
    }
    assert stored_workflow["steps"][0]["runtime"]["tierPreview"] == {
        "profileId": "codex-default",
        "profileVersion": "version-17",
        "model": "gpt-review",
        "effort": "xhigh",
    }


def test_create_task_shaped_recurring_schedule_lifts_snake_case_artifact_aliases(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
    caller_runtime_profile_session: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    test_client, _service, _user = client
    test_client.app.dependency_overrides[get_async_session] = (
        lambda: caller_runtime_profile_session
    )
    next_run_at = datetime.now(UTC) + timedelta(hours=1)
    artifact_service = SimpleNamespace(
        read=AsyncMock(
            return_value=(
                SimpleNamespace(),
                json.dumps(
                    {"workflow": {"instructions": "Saved schedule input"}}
                ).encode(),
            )
        )
    )
    monkeypatch.setattr(
        executions_module,
        "get_temporal_artifact_service",
        _caller_owned_artifact_factory(artifact_service),
    )

    with patch(
        "api_service.services.recurring_workflows_service.RecurringWorkflowsService"
    ) as service_cls:
        service = service_cls.return_value
        service.create_definition = AsyncMock(
            return_value=SimpleNamespace(
                id=uuid4(),
                name="Inline schedule",
                cron="0 * * * *",
                timezone="UTC",
                next_run_at=next_run_at,
            )
        )

        response = test_client.post(
            "/api/executions",
            json={
                "type": "workflow",
                "payload": {
                    "input_artifact_ref": "artifact://input/1",
                    "plan_artifact_ref": "artifact://plan/1",
                    "failure_policy": "fail_fast",
                    "schedule": {
                        "mode": "recurring",
                        "cron": "0 * * * *",
                    },
                    "workflow": {"instructions": "Run this on a schedule"},
                },
            },
        )

    assert response.status_code == 201, response.json()
    target = service.create_definition.await_args.kwargs["target"]
    assert target["inputArtifactRef"] == "artifact://input/1"
    assert target["planArtifactRef"] == "artifact://plan/1"
    assert target["failurePolicy"] == "fail_fast"
    artifact_service.read.assert_awaited_once()
    assert artifact_service.read.await_args.kwargs["artifact_id"] == "1"


def test_create_task_shaped_recurring_schedule_preserves_missing_policy(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
    caller_runtime_profile_session: SimpleNamespace,
) -> None:
    test_client, _service, _user = client
    test_client.app.dependency_overrides[get_async_session] = (
        lambda: caller_runtime_profile_session
    )
    next_run_at = datetime.now(UTC) + timedelta(hours=1)

    with patch(
        "api_service.services.recurring_workflows_service.RecurringWorkflowsService"
    ) as service_cls:
        service = service_cls.return_value
        service.create_definition = AsyncMock(
            return_value=SimpleNamespace(
                id=uuid4(),
                name="Inline schedule",
                cron="0 * * * *",
                timezone="UTC",
                next_run_at=next_run_at,
            )
        )

        response = test_client.post(
            "/api/executions",
            json={
                "type": "workflow",
                "payload": {
                    "schedule": {
                        "mode": "recurring",
                        "cron": "0 * * * *",
                    },
                    "workflow": {
                        "instructions": "Run this on a schedule",
                    },
                },
            },
        )

    assert response.status_code == 201, response.json()
    assert service.create_definition.await_args.kwargs["policy"] is None


def test_create_task_shaped_recurring_schedule_allows_global_scope_for_operator(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
    caller_runtime_profile_session: SimpleNamespace,
) -> None:
    # Single-user (#4351): the admitted operator authors every scope; scope
    # persists as history-compatible provenance, never an owner gate.
    test_client, _service, _user = client
    test_client.app.dependency_overrides[get_async_session] = (
        lambda: caller_runtime_profile_session
    )
    next_run_at = datetime.now(UTC) + timedelta(hours=1)

    with patch(
        "api_service.services.recurring_workflows_service.RecurringWorkflowsService"
    ) as service_cls:
        service = service_cls.return_value
        service.create_definition = AsyncMock(
            return_value=SimpleNamespace(
                id=uuid4(),
                name="Global schedule",
                cron="0 * * * *",
                timezone="UTC",
                next_run_at=next_run_at,
            )
        )

        response = test_client.post(
            "/api/executions",
            json={
                "type": "workflow",
                "payload": {
                    "schedule": {
                        "mode": "recurring",
                        "cron": "0 * * * *",
                        "scopeType": "global",
                    },
                    "workflow": {
                        "instructions": "Run this on a schedule",
                    },
                },
            },
        )

    assert response.status_code == 201, response.json()
    service.create_definition.assert_awaited()
    assert service.create_definition.await_args.kwargs["owner_user_id"] is None


def test_create_task_shaped_recurring_schedule_validation_maps_to_422(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
    caller_runtime_profile_session: SimpleNamespace,
) -> None:
    test_client, _service, _user = client
    test_client.app.dependency_overrides[get_async_session] = (
        lambda: caller_runtime_profile_session
    )

    with patch(
        "api_service.services.recurring_workflows_service.RecurringWorkflowsService"
    ) as service_cls:
        service = service_cls.return_value
        service.create_definition = AsyncMock(
            side_effect=RecurringWorkflowValidationError(
                "target.workflowType is required"
            )
        )

        response = test_client.post(
            "/api/executions",
            json={
                "type": "workflow",
                "payload": {
                    "schedule": {
                        "mode": "recurring",
                        "cron": "0 * * * *",
                    },
                    "workflow": {
                        "instructions": "Run this on a schedule",
                    },
                },
            },
        )

    assert response.status_code == 422
    assert response.json()["detail"] == {
        "code": "invalid_recurring_workflow",
        "message": "target.workflowType is required",
    }

def test_create_execution_surfaces_domain_validation_errors(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client
    service.create_execution.side_effect = TemporalExecutionValidationError(
        "Unsupported workflow type: MoonMind.Unknown"
    )

    response = test_client.post(
        "/api/executions",
        json={"workflowType": "MoonMind.Unknown"},
    )

    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "invalid_execution_request"


def test_create_execution_rejects_user_workflow_without_plan_source(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client

    response = test_client.post(
        "/api/executions",
        json={
            "workflowType": "MoonMind.UserWorkflow",
            "title": "Run",
            "initialParameters": {},
        },
    )

    assert response.status_code == 422
    service.create_execution.assert_not_awaited()


def test_create_execution_routes_directly_to_temporal(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client
    record = _build_execution_record()
    record.memo["title"] = "Test direct temporal"
    service.create_execution.return_value = record

    response = test_client.post(
        "/api/executions",
        json={
            "workflowType": "MoonMind.UserWorkflow",
            "title": "Test direct temporal",
            "initialParameters": {
                "workflow": {"instructions": "Test direct temporal"}
            },
        },
    )

    assert response.status_code == 201
    assert response.json()["title"] == "Test direct temporal"
    service.create_execution.assert_awaited_once()

def test_create_execution_persists_task_input_snapshot_for_direct_run_submission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = FastAPI()
    app.include_router(router)
    service = AsyncMock()
    record = _build_execution_record(has_workflow_input_snapshot=False)
    record.parameters = {
        "repository": "Moon/Mind",
        "targetRuntime": "codex_cli",
        "workflow": {
            "title": "Direct run",
            "instructions": "Implement the persisted direct run.",
        },
    }
    service.create_execution.return_value = record
    app.dependency_overrides[_get_service] = lambda: service
    _override_temporal_client(app)
    _override_user_dependencies(app, is_superuser=False)
    session = AsyncMock()
    session.execute.return_value = _ExecuteResult([])
    app.dependency_overrides[get_async_session] = lambda: session
    monkeypatch.setattr(settings.temporal_dashboard, "actions_enabled", True)
    monkeypatch.setattr(
        settings.temporal_dashboard, "temporal_workflow_editing_enabled", True
    )

    async def _persist_snapshot(**kwargs) -> str:
        assert kwargs["payload"] == {
            "repository": "Moon/Mind",
            "targetRuntime": "codex_cli",
            "requiredCapabilities": [],
        }
        assert kwargs["task_payload"] == {
            "title": "Direct run",
            "instructions": "Implement the persisted direct run.",
        }
        assert kwargs["source_kind"] == "create"
        target_record = kwargs["record"]
        target_record.memo = {
            **dict(target_record.memo or {}),
            "task_input_snapshot_ref": "art_snapshot_direct",
            "task_input_snapshot_version": 1,
            "task_input_snapshot_source_kind": "create",
        }
        return "art_snapshot_direct"

    persist_mock = AsyncMock(side_effect=_persist_snapshot)
    monkeypatch.setattr(
        "api_service.api.routers.executions._persist_original_workflow_input_snapshot",
        persist_mock,
    )

    with TestClient(app) as test_client:
        response = test_client.post(
            "/api/executions",
            json={
                "workflowType": "MoonMind.UserWorkflow",
                "title": "Direct run",
                "initialParameters": {
                    "repository": "Moon/Mind",
                    "targetRuntime": "codex_cli",
                    "workflow": {
                        "title": "Conflicting retry",
                        "instructions": "Do not snapshot the replay payload.",
                    },
                },
            },
        )

    assert response.status_code == 201
    body = response.json()
    assert body["taskInputSnapshot"]["available"] is True
    assert body["taskInputSnapshot"]["artifactRef"] == "art_snapshot_direct"
    persist_mock.assert_awaited_once()
    session.commit.assert_awaited_once()
    session.refresh.assert_awaited_once_with(record)


def test_task_submission_snapshot_uses_input_artifact_for_stripped_step_instructions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = FastAPI()
    app.include_router(router)
    service = AsyncMock()
    record = _build_execution_record(has_workflow_input_snapshot=False)
    service.create_execution.return_value = record
    app.dependency_overrides[_get_service] = lambda: service
    _override_temporal_client(app)
    _override_user_dependencies(app, is_superuser=False)
    session = AsyncMock()
    session.execute.return_value = _ExecuteResult([])
    app.dependency_overrides[get_async_session] = lambda: session
    monkeypatch.setattr(settings.temporal_dashboard, "actions_enabled", True)
    monkeypatch.setattr(
        settings.temporal_dashboard, "temporal_workflow_editing_enabled", True
    )

    artifact_service = SimpleNamespace(
        read=AsyncMock(
            return_value=(
                SimpleNamespace(artifact_id="art-full-input"),
                json.dumps(
                    {
                        "workflow": {
                            "steps": [
                                {
                                    "id": "step-1",
                                    "instructions": "Primary inline instructions.",
                                },
                                {
                                    "id": "step-2",
                                    "instructions": "Full artifact instructions.",
                                },
                            ]
                        }
                    }
                ).encode(),
            )
        )
    )
    monkeypatch.setattr(
        "api_service.api.routers.executions.get_temporal_artifact_service",
        _caller_owned_artifact_factory(artifact_service),
    )

    captured: dict[str, object] = {}

    async def _persist_snapshot(**kwargs) -> str:
        captured.update(kwargs)
        target_record = kwargs["record"]
        target_record.memo = {
            **dict(target_record.memo or {}),
            "task_input_snapshot_ref": "art_snapshot_hydrated_create",
            "task_input_snapshot_version": 1,
            "task_input_snapshot_source_kind": "create",
        }
        return "art_snapshot_hydrated_create"

    persist_mock = AsyncMock(side_effect=_persist_snapshot)
    monkeypatch.setattr(
        "api_service.api.routers.executions._persist_original_workflow_input_snapshot_from_parameters",
        persist_mock,
    )

    with TestClient(app) as test_client:
        response = test_client.post(
            "/api/executions",
            json={
                "type": "workflow",
                "payload": {
                    "repository": "Moon/Mind",
                    "targetRuntime": "codex_cli",
                    "inputArtifactRef": "art-full-input",
                    "workflow": {
                        "instructions": "Top level stays inline.",
                        "runtime": {"mode": "codex_cli"},
                        "steps": [
                            {
                                "id": "step-1",
                                "instructions": "Top level stays inline.",
                            },
                            {"id": "step-2", "title": "Stripped later step"},
                        ],
                    },
                },
            },
        )

    assert response.status_code == 201
    persist_mock.assert_awaited_once()
    assert captured["parameters"]["workflow"]["steps"][1] == {
        "id": "step-2",
        "title": "Stripped later step",
    }
    assert captured["input_artifact_ref"] == "art-full-input"
    assert captured["source_kind"] == "create"
    session.commit.assert_awaited_once()


def test_create_execution_enforces_idempotency(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, _user = client
    service.find_create_execution.return_value = None
    service.create_execution.return_value = _build_execution_record()

    response = test_client.post(
        "/api/executions",
        json={
            "workflowType": "MoonMind.UserWorkflow",
            "idempotencyKey": "idem-123",
            "initialParameters": {
                "workflow": {"instructions": "Test idempotent create"}
            },
        },
    )

    assert response.status_code == 201
    called_kwargs = service.create_execution.await_args.kwargs
    assert called_kwargs["idempotency_key"] == "idem-123"

def test_list_executions_allows_cross_owner_queries_for_operator() -> None:
    # Single-user (#4351): ownerId is a provenance selector; the admitted
    # operator lists every instance execution.
    temporal_client = _dashboard_list_temporal_client([])
    app, _service, _session = _dashboard_list_app(temporal_client, is_superuser=False)
    owner_id = str(uuid4())

    with TestClient(app) as test_client:
        response = test_client.get("/api/executions", params={"ownerId": owner_id})

    assert response.status_code == 200
    query = temporal_client.list_workflows.call_args.kwargs["query"]
    assert f'mm_owner_id="{owner_id}"' in query

def test_describe_execution_shows_foreign_workflow_to_operator(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    # Single-user (#4351): every instance execution is visible to the
    # admitted operator; record owner fields are provenance, not gates.
    test_client, service, user = client
    record = _build_execution_record(owner_id=str(uuid4()))
    record.workflow_id = "mm:foreign"
    service.describe_execution.return_value = record

    response = test_client.get("/api/executions/mm:foreign")

    assert response.status_code == 200
    assert response.json()["workflowId"] == "mm:foreign"
    assert str(user.id) != service.describe_execution.return_value.owner_id

def test_owner_product_detail_surfaces_operator_child_parent_links() -> None:
    """MoonLadderStudios/MoonMind#3947 R3: the owning user reaches operator
    children through parent links on the product detail payload.

    The product link itself must stay reachable (200) after exclusions were
    introduced, carrying the AgentRun parent link (``agentRunId``) and the
    merge-automation child link (``mergeAutomation.workflowId``).
    """
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    user = _override_user_dependencies(app, is_superuser=False)
    record = _build_execution_record(owner_id=str(user.id))
    record.parameters = {
        "publishMode": "pr",
        "mergeAutomation": {"enabled": True},
    }
    record.memo = {
        **record.memo,
        "agentRunId": "6f8b6bf7-6e0c-4d71-9b08-18d489f17a8d",
        "merge_automation": {
            "enabled": True,
            "status": "awaiting_child",
            "childWorkflowId": "merge-automation:mm:wf-1:pr:1614:head:abc123",
        },
    }
    mock_service.describe_execution.return_value = record
    app.dependency_overrides[_get_service] = lambda: mock_service
    _override_query_client(
        app,
        progress={
            "total": 1,
            "pending": 0,
            "ready": 0,
            "executing": 0,
            "awaitingExternal": 1,
            "reviewing": 0,
            "completed": 0,
            "failed": 0,
            "skipped": 0,
            "canceled": 0,
            "currentStepTitle": None,
            "updatedAt": "2026-04-08T12:00:00Z",
        },
        summary={
            "status": "waiting",
            "prNumber": 1614,
            "prUrl": "https://github.com/MoonLadderStudios/MoonMind/pull/1614",
            "latestHeadSha": "abc123",
            "blockers": [],
            "resolverChildWorkflowIds": [],
            "artifactRefs": {},
        },
        ledger={
            "workflowId": "mm:wf-1",
            "runId": "run-2",
            "runScope": "latest",
            "steps": [],
        },
    )

    with TestClient(app) as test_client:
        response = test_client.get("/api/executions/mm:wf-1")

    assert response.status_code == 200
    body = response.json()
    assert body["workflowId"] == "mm:wf-1"
    assert body["agentRunId"] == "6f8b6bf7-6e0c-4d71-9b08-18d489f17a8d"
    merge_automation = body["mergeAutomation"]
    assert (
        merge_automation["workflowId"]
        == "merge-automation:mm:wf-1:pr:1614:head:abc123"
    )


def test_owner_product_detail_surfaces_publication_recovery_parent_link() -> None:
    """MoonLadderStudios/MoonMind#3947 R3: the owning user reaches the
    publication-recovery diagnostic through the parent execution detail.

    The recovery child has no standalone product route; its read model is the
    parent detail ``actions.actionEvidence.retryPublication`` evidence carrying
    the child ``publicationRecoveryWorkflowId`` link.
    """
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    user = _override_user_dependencies(app, is_superuser=False)
    record = _build_execution_record(
        owner_id=str(user.id), state=MoonMindWorkflowState.FAILED
    )
    record.finish_summary_json = {
        "controlStop": {
            "workspaceHeadRef": "artifact://workspace/final",
            "remainingWorkRef": "artifact://remaining/final",
            "auxiliaryOutcomes": {
                "gitPublication": {
                    "status": "failed",
                    "recoveryWorkflowId": "publication-recovery:mm:wf-1:publish-1",
                    "recoveryResult": "pending",
                    "recoveryContract": {
                        "sourceWorkflowId": record.workflow_id,
                        "sourceRunId": record.run_id,
                        "sourceSemanticOutcome": "failed",
                        "target": {
                            "kind": "publication",
                            "publicationKind": "pull_request",
                            "sourcePublicationOperationId": "publish-1",
                            "semanticContext": "incomplete_draft_handoff",
                        },
                        "continuation": {
                            "phase": "resume_publication",
                            "candidateRef": "artifact://workspace/final",
                        },
                        "intent": {
                            "repository": "MoonLadderStudios/MoonMind",
                            "baseRef": "main",
                            "headRef": "issue-3947",
                            "mode": "draft_pr",
                            "branchPolicy": "reuse_exact_head",
                            "githubAuthorityRef": "managed-secret://github/source",
                        },
                        "candidateAccepted": False,
                        "hasPublishableChange": True,
                        "publicationAuthorityCurrent": True,
                    },
                }
            },
        }
    }
    mock_service.describe_execution.return_value = record
    app.dependency_overrides[_get_service] = lambda: mock_service
    _override_query_client(
        app,
        progress={
            "total": 1,
            "pending": 0,
            "ready": 0,
            "executing": 0,
            "awaitingExternal": 0,
            "reviewing": 0,
            "completed": 0,
            "failed": 1,
            "skipped": 0,
            "canceled": 0,
            "currentStepTitle": None,
            "updatedAt": "2026-04-08T12:00:00Z",
        },
        summary={
            "status": "failed",
            "prNumber": None,
            "prUrl": None,
            "latestHeadSha": "abc123",
            "blockers": [],
            "resolverChildWorkflowIds": [],
            "artifactRefs": {},
        },
        ledger={
            "workflowId": "mm:wf-1",
            "runId": "run-2",
            "runScope": "latest",
            "steps": [],
        },
    )

    with TestClient(app) as test_client:
        response = test_client.get("/api/executions/mm:wf-1")

    assert response.status_code == 200
    body = response.json()
    assert body["workflowId"] == "mm:wf-1"
    retry_publication = body["actions"]["actionEvidence"]["retryPublication"]
    assert (
        retry_publication["publicationRecoveryWorkflowId"]
        == "publication-recovery:mm:wf-1:publish-1"
    )


def test_other_owner_product_detail_visible_to_operator(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    """Single-user (#4351): instance detail — including child links — is
    readable by the admitted operator regardless of recorded owner."""
    test_client, service, user = client
    record = _build_execution_record(owner_id=str(uuid4()))
    record.memo = {
        **record.memo,
        "agentRunId": "other-owner-agent-run",
        "merge_automation": {
            "enabled": True,
            "status": "awaiting_child",
            "childWorkflowId": "merge-automation:mm:foreign:pr:9:head:def456",
        },
    }
    service.describe_execution.return_value = record

    response = test_client.get("/api/executions/mm:foreign")

    assert response.status_code == 200
    assert str(user.id) != record.owner_id
    body = response.json()
    assert body["agentRunId"] == "other-owner-agent-run"
    assert (
        body["mergeAutomation"]["workflowId"]
        == "merge-automation:mm:foreign:pr:9:head:def456"
    )


def test_operator_type_detail_stays_out_of_product_cards_for_non_admin(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    """MoonLadderStudios/MoonMind#3947 R3: an operator-typed execution stays
    out of ordinary product cards with no internal-type disclosure."""
    from moonmind.workflows.temporal.workflow_registry import (
        WorkflowProjectionExcluded as _Excluded,
    )

    test_client, service, _user = client
    service.describe_execution.side_effect = _Excluded("MoonMind.AgentRun")

    response = test_client.get("/api/executions/mm:operator-1")

    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "execution_not_found"
    assert "MoonMind.AgentRun" not in response.text
    assert "agentRunId" not in response.text


def test_describe_execution_allows_search_attribute_owner_id_fallback(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, user = client
    record = _build_execution_record(owner_id=str(user.id))
    record.owner_id = ""
    record.search_attributes["mm_owner_id"] = [str(user.id)]
    service.describe_execution.return_value = record

    response = test_client.get("/api/executions/mm:wf-1")

    assert response.status_code == 200
    assert response.json()["workflowId"] == "mm:wf-1"

def test_describe_execution_source_temporal_uses_projection_fallback_when_sync_fails(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    test_client, service, user = client
    service.describe_execution.return_value = _build_execution_record(
        owner_id=str(user.id)
    )

    async def _raise_sync_failure(*_args, **_kwargs):
        raise RuntimeError("temporal unavailable")

    monkeypatch.setattr("api_service.api.routers.executions.RPCError", RuntimeError)
    monkeypatch.setattr(
        "api_service.core.sync.fetch_and_sync_execution",
        _raise_sync_failure,
    )

    response = test_client.get("/api/executions/mm:wf-1", params={"source": "temporal"})

    assert response.status_code == 200
    assert response.json()["workflowId"] == "mm:wf-1"
    assert service.describe_execution.await_args.kwargs["include_orphaned"] is True

def test_describe_execution_rolls_back_session_when_temporal_sync_commit_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = FastAPI()
    app.include_router(router)
    service = AsyncMock()
    user = _override_user_dependencies(app, is_superuser=False)
    service.describe_execution.return_value = _build_execution_record(
        owner_id=str(user.id)
    )
    service.list_dependents.return_value = []
    service.enrich_dependency_summaries.return_value = []
    app.dependency_overrides[_get_service] = lambda: service
    _override_query_client(app, progress={"total": 0})

    session = AsyncMock()
    session.commit.side_effect = RuntimeError("db flush failed")

    async def _override_session():
        yield session

    async def _sync_success(*_args, **_kwargs):
        return None

    app.dependency_overrides[get_async_session] = _override_session
    monkeypatch.setattr(
        "api_service.core.sync.fetch_and_sync_execution",
        _sync_success,
    )

    with TestClient(app) as test_client:
        response = test_client.get(
            "/api/executions/mm:wf-1", params={"source": "temporal"}
        )

    assert response.status_code == 200
    session.rollback.assert_awaited_once()
    assert service.describe_execution.await_args.kwargs["include_orphaned"] is True

def test_describe_execution_source_temporal_returns_503_when_no_fallback_record(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    test_client, service, _user = client
    service.describe_execution.side_effect = TemporalExecutionNotFoundError(
        "Workflow execution mm:wf-missing was not found"
    )

    async def _raise_sync_failure(*_args, **_kwargs):
        raise RuntimeError("temporal unavailable")

    monkeypatch.setattr("api_service.api.routers.executions.RPCError", RuntimeError)
    monkeypatch.setattr(
        "api_service.core.sync.fetch_and_sync_execution",
        _raise_sync_failure,
    )

    response = test_client.get(
        "/api/executions/mm:wf-missing",
        params={"source": "temporal"},
    )

    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "temporal_unavailable"

def test_update_execution_invalid_update_name_returns_contract_error(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, user = client
    service.describe_execution.return_value = _build_execution_record(
        owner_id=str(user.id), has_workflow_input_snapshot=False
    )
    service.update_execution.side_effect = TemporalExecutionValidationError(
        "Unsupported update name: UnknownUpdate"
    )

    response = test_client.post(
        "/api/executions/mm:test/update",
        json={"updateName": "UnknownUpdate"},
    )

    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "invalid_update_request"

def test_signal_execution_invalid_signal_name_returns_contract_error(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, user = client
    service.describe_execution.return_value = SimpleNamespace(owner_id=str(user.id))
    service.signal_execution.side_effect = TemporalExecutionValidationError(
        "Unsupported signal name: UnknownSignal"
    )

    response = test_client.post(
        "/api/executions/mm:test/signal",
        json={"signalName": "UnknownSignal"},
    )

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "signal_rejected"


def test_signal_execution_routes_skip_dependency_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    record = _build_execution_record(state=MoonMindWorkflowState.WAITING_ON_DEPENDENCIES)
    record.memo["intervention_audit"] = [
        {
            "action": "skip_dependency_wait",
            "transport": "temporal_update",
            "summary": "Dependency wait skipped by operator.",
            "createdAt": "2026-03-31T01:02:03Z",
        }
    ]
    mock_service.describe_execution.return_value = record
    mock_service.signal_execution.return_value = record
    app.dependency_overrides[_get_service] = lambda: mock_service
    _override_temporal_client(app)
    _override_user_dependencies(app, is_superuser=True)
    monkeypatch.setattr(settings.temporal_dashboard, "actions_enabled", True)

    with TestClient(app) as test_client:
        response = test_client.post(
            "/api/executions/mm:wf-1/signal",
            json={"signalName": "SkipDependencyWait", "payload": {}},
        )

    assert response.status_code == 202
    called = mock_service.signal_execution.await_args.kwargs
    assert called["signal_name"] == "SkipDependencyWait"
    assert called["payload"] == {}
    body = response.json()
    assert body["actions"]["canSkipDependencyWait"] is False
    assert body["interventionAudit"][0]["action"] == "skip_dependency_wait"

def test_cancel_execution_passes_reject_action_to_service() -> None:
    for test_client, service in _client_with_service():
        service.describe_execution.return_value = _build_execution_record(
            state=MoonMindWorkflowState.AWAITING_EXTERNAL
        )
        rejected = _build_execution_record(state=MoonMindWorkflowState.CANCELED)
        rejected.close_status = "canceled"
        rejected.memo["intervention_audit"] = [
            {
                "action": "reject",
                "transport": "temporal_cancel",
                "summary": "Rejected by operator.",
                "createdAt": "2026-03-31T01:02:03Z",
            }
        ]
        service.cancel_execution.return_value = rejected

        response = test_client.post(
            "/api/executions/mm:wf-1/cancel",
            json={
                "action": "reject",
                "graceful": True,
                "reason": "Rejected by operator.",
            },
        )

        assert response.status_code == 202
        called = service.cancel_execution.await_args.kwargs
        assert called["action"] == "reject"
        assert called["graceful"] is True
        assert called["reason"] == "Rejected by operator."
        assert response.json()["interventionAudit"][0]["action"] == "reject"

def test_cancel_execution_rejection_returns_actionable_conflict() -> None:
    """A cancel the execution cannot process must not report success.

    Returning 202 for an undeliverable cancel leaves the operator with no
    signal at all: the next projection refresh restores the live Temporal
    state, so the row looks untouched and the command appears to do nothing.
    """

    for test_client, service in _client_with_service():
        service.describe_execution.return_value = _build_execution_record(
            state=MoonMindWorkflowState.AWAITING_SLOT
        )
        service.cancel_execution.side_effect = (
            TemporalExecutionCancelUndeliverableError(
                "Cancellation was requested and Temporal will retain it, but this "
                "execution's workflow task has failed 94 consecutive times, so the "
                "workflow cannot process it. Use Force cancel to terminate the "
                "execution now, which does not require the workflow to run."
            )
        )

        response = test_client.post(
            "/api/executions/mm:wf-1/cancel",
            json={"graceful": True},
        )

        assert response.status_code == 409
        detail = response.json()["detail"]
        assert detail["code"] == "cancel_rejected"
        assert "Force cancel" in detail["message"]


def test_cancel_execution_transport_failure_returns_retryable_status() -> None:
    """A transport failure must not be reported as a permanent conflict.

    Clients treat 409 as a request that can never succeed, so a Temporal outage
    would leave the execution running with no retry.
    """

    for test_client, service in _client_with_service():
        service.describe_execution.return_value = _build_execution_record(
            state=MoonMindWorkflowState.AWAITING_SLOT
        )
        service.cancel_execution.side_effect = TemporalExecutionValidationError(
            "Temporal cancel failed: connection reset"
        )

        response = test_client.post(
            "/api/executions/mm:wf-1/cancel",
            json={"graceful": True},
        )

        assert response.status_code == 503
        assert response.json()["detail"]["code"] == "cancel_unavailable"


def test_cancel_execution_authorizes_projection_only_child_target() -> None:
    for test_client, service in _client_with_service():
        child = _build_execution_record(state=MoonMindWorkflowState.AWAITING_SLOT)
        child.workflow_id = (
            "resolver:mm:parent:pr:1634:head:"
            "5ed0c032789b901b99da93eaa4877de6609fdf35:1"
        )
        canceled = _build_execution_record(state=MoonMindWorkflowState.CANCELED)
        canceled.workflow_id = child.workflow_id
        canceled.close_status = "canceled"
        service.describe_cancel_target_execution.return_value = child
        service.cancel_execution.return_value = canceled

        response = test_client.post(
            f"/api/executions/{child.workflow_id}/cancel",
            json={"graceful": True, "reason": "stop child"},
        )

        assert response.status_code == 202
        service.describe_cancel_target_execution.assert_awaited_once_with(
            child.workflow_id
        )
        called = service.cancel_execution.await_args.kwargs
        assert called["workflow_id"] == child.workflow_id
        assert called["reason"] == "stop child"
        assert called["graceful"] is True

def test_cancel_execution_authorizes_projection_only_nested_parent(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, user = client
    child = _build_execution_record(
        state=MoonMindWorkflowState.AWAITING_SLOT,
        owner_id="",
    )
    child.workflow_id = "mm:parent:agent:child-1"
    child.search_attributes = {}
    child.owner_type = None

    parent = _build_execution_record(owner_id=str(user.id))
    parent.workflow_id = "mm:parent"

    canceled = _build_execution_record(state=MoonMindWorkflowState.CANCELED)
    canceled.workflow_id = child.workflow_id
    canceled.close_status = "canceled"

    service.describe_cancel_target_execution.return_value = child
    service.describe_execution.return_value = parent
    service.cancel_execution.return_value = canceled

    response = test_client.post(
        f"/api/executions/{child.workflow_id}/cancel",
        json={"graceful": True, "reason": "stop nested child"},
    )

    assert response.status_code == 202
    # Single-user (#4351): instance visibility needs no parent-ownership
    # fallback lookup; the admitted operator cancels any instance record.
    service.describe_execution.assert_not_awaited()
    called = service.cancel_execution.await_args.kwargs
    assert called["workflow_id"] == child.workflow_id
    assert called["reason"] == "stop nested child"

def test_serialize_execution_treats_system_owner_id_as_system_owner_type() -> None:
    record = SimpleNamespace(
        close_status=None,
        search_attributes={"mm_entry": "run"},
        memo={},
        owner_id="system",
        entry="run",
        workflow_type=SimpleNamespace(value="MoonMind.UserWorkflow"),
        state=MoonMindWorkflowState.INITIALIZING,
        workflow_id="wf-1",
        namespace="moonmind",
        run_id="run-1",
        artifact_refs=[],
        created_at="2026-03-06T00:00:00Z",
        started_at="2026-03-06T00:00:00Z",
        updated_at="2026-03-06T00:00:00Z",
        closed_at=None,
        integration_state=None,
    )

    payload = _serialize_execution(record)

    assert payload.owner_type == "system"
    assert payload.owner_id == "system"

def test_serialize_execution_leaves_immediate_run_unscheduled() -> None:
    created_at = datetime(2026, 3, 6, 0, 0, tzinfo=UTC)
    record = SimpleNamespace(
        close_status=None,
        search_attributes={"mm_entry": "run"},
        memo={},
        owner_id="user-1",
        entry="run",
        workflow_type=SimpleNamespace(value="MoonMind.UserWorkflow"),
        state=MoonMindWorkflowState.EXECUTING,
        workflow_id="wf-1",
        namespace="moonmind",
        run_id="run-1",
        artifact_refs=[],
        scheduled_for=None,
        created_at=created_at,
        started_at=created_at,
        updated_at=created_at,
        closed_at=None,
        integration_state=None,
    )

    payload = _serialize_execution(record)

    assert payload.scheduled_for is None
    assert payload.created_at == created_at

def test_serialize_execution_surfaces_recurring_schedule_provenance() -> None:
    created_at = datetime(2026, 3, 6, 0, 0, tzinfo=UTC)
    record = SimpleNamespace(
        close_status=None,
        search_attributes={"mm_entry": "run"},
        memo={},
        owner_id="user-1",
        entry="run",
        workflow_type=SimpleNamespace(value="MoonMind.UserWorkflow"),
        state=MoonMindWorkflowState.EXECUTING,
        workflow_id="wf-1",
        namespace="moonmind",
        run_id="run-1",
        artifact_refs=[],
        scheduled_for=None,
        created_at=created_at,
        started_at=created_at,
        updated_at=created_at,
        closed_at=None,
        integration_state=None,
        parameters={"system": {"recurrence": {"definitionId": "schedule-alpha"}}},
    )

    payload = _serialize_execution(record).model_dump(by_alias=True)

    assert payload["recurrence"] == {
        "definitionId": "schedule-alpha",
        "href": "/schedules/schedule-alpha",
    }


def test_serialize_execution_surfaces_recurring_schedule_provenance_from_memo() -> None:
    created_at = datetime(2026, 3, 6, 0, 0, tzinfo=UTC)
    record = SimpleNamespace(
        close_status=None,
        search_attributes={"mm_entry": "run"},
        memo={"definitionId": "schedule-from-memo"},
        owner_id="user-1",
        entry="run",
        workflow_type=SimpleNamespace(value="MoonMind.UserWorkflow"),
        state=MoonMindWorkflowState.EXECUTING,
        workflow_id="wf-1",
        namespace="moonmind",
        run_id="run-1",
        artifact_refs=[],
        scheduled_for=None,
        created_at=created_at,
        started_at=created_at,
        updated_at=created_at,
        closed_at=None,
        integration_state=None,
        parameters={},
    )

    payload = _serialize_execution(record).model_dump(by_alias=True)

    assert payload["recurrence"] == {
        "definitionId": "schedule-from-memo",
        "href": "/schedules/schedule-from-memo",
    }


def test_execution_recurrence_provenance_ignores_non_mapping_params() -> None:
    assert _execution_recurrence_provenance(None) is None
    assert _execution_recurrence_provenance(None, {"definitionId": "memo-schedule"}) == {
        "definitionId": "memo-schedule",
        "href": "/schedules/memo-schedule",
    }


def test_serialize_execution_falls_back_to_updated_at_without_scheduled_time() -> None:
    updated_at = datetime(2026, 3, 6, 0, 0, tzinfo=UTC)
    record = SimpleNamespace(
        close_status=None,
        search_attributes={"mm_entry": "run"},
        memo={},
        owner_id="user-1",
        entry="run",
        workflow_type=SimpleNamespace(value="MoonMind.UserWorkflow"),
        state=MoonMindWorkflowState.EXECUTING,
        workflow_id="wf-1",
        namespace="moonmind",
        run_id="run-1",
        artifact_refs=[],
        scheduled_for=None,
        created_at=None,
        updated_at=updated_at,
        closed_at=None,
        integration_state=None,
    )

    payload = _serialize_execution(record)

    assert payload.created_at == updated_at
    assert payload.scheduled_for is None

def test_serialize_execution_surfaces_runtime_model_effort_priority_from_parameters() -> None:
    """Ensure runtime/model/effort/priority stored in record.parameters are surfaced."""
    record = SimpleNamespace(
        close_status=None,
        search_attributes={"mm_entry": "run"},
        memo={"title": "RT test", "summary": "OK"},
        owner_id="user-1",
        entry="run",
        workflow_type=SimpleNamespace(value="MoonMind.UserWorkflow"),
        state=MoonMindWorkflowState.EXECUTING,
        workflow_id="mm:rt-1",
        namespace="moonmind",
        run_id="run-1",
        artifact_refs=[],
        created_at="2026-03-19T00:00:00Z",
        started_at="2026-03-19T00:00:00Z",
        updated_at="2026-03-19T00:00:00Z",
        closed_at=None,
        integration_state=None,
        parameters={
            "targetRuntime": "codex",
            "model": "gpt-5-codex",
            "effort": "high",
            "priority": 4,
        },
        paused=False,
        waiting_reason=None,
        attention_required=False,
    )

    payload = _serialize_execution(record)

    # Verify Python field values
    assert payload.target_runtime == "codex"
    assert payload.model == "gpt-5-codex"
    assert payload.effort == "high"
    assert payload.priority == 4

    # Verify JSON serialization uses camelCase aliases (what the frontend sees)
    dumped = payload.model_dump(by_alias=True)
    assert dumped["targetRuntime"] == "codex"
    assert dumped["model"] == "gpt-5-codex"
    assert dumped["effort"] == "high"
    assert dumped["priority"] == 4

def test_serialize_execution_handles_missing_and_malformed_priority_sources() -> None:
    record = _build_execution_record(state=MoonMindWorkflowState.EXECUTING)
    record.parameters = None

    payload = _serialize_execution(record)

    assert payload.priority is None

    record.parameters = {"task": "not-a-task-payload"}
    payload = _serialize_execution(record)

    assert payload.priority is None

def test_serialize_execution_surfaces_runtime_from_nested_parameters_runtime_key() -> None:
    """Some payloads store mode under parameters.runtime.mode without top-level targetRuntime."""
    record = SimpleNamespace(
        close_status=None,
        search_attributes={"mm_entry": "run"},
        memo={"title": "Nested RT", "summary": "OK"},
        owner_id="user-1",
        entry="run",
        workflow_type=SimpleNamespace(value="MoonMind.UserWorkflow"),
        state=MoonMindWorkflowState.EXECUTING,
        workflow_id="mm:rt-nested",
        namespace="moonmind",
        run_id="run-1",
        artifact_refs=[],
        created_at="2026-03-19T00:00:00Z",
        started_at="2026-03-19T00:00:00Z",
        updated_at="2026-03-19T00:00:00Z",
        closed_at=None,
        integration_state=None,
        parameters={
            "runtime": {"mode": "claude_code", "model": "claude-sonnet-test"},
        },
        paused=False,
        waiting_reason=None,
        attention_required=False,
    )

    payload = _serialize_execution(record)

    assert payload.target_runtime == "claude_code"
    dumped = payload.model_dump(by_alias=True)
    assert dumped["targetRuntime"] == "claude_code"

def test_serialize_execution_surfaces_runtime_fields_from_task_runtime_payload() -> None:
    record = _build_execution_record(state=MoonMindWorkflowState.EXECUTING)
    record.parameters = {
        "workflow": {
            "instructions": "Reconstruct this draft.",
            "runtime": {
                "mode": "claude_code",
                "model": "claude-3.7-sonnet",
                "effort": "low",
                "profileId": "profile:claude-default",
            },
        },
    }

    payload = _serialize_execution(record)
    dumped = payload.model_dump(by_alias=True)

    assert dumped["targetRuntime"] == "claude_code"
    assert dumped["model"] == "claude-3.7-sonnet"
    assert dumped["resolvedModel"] == "claude-3.7-sonnet"
    assert dumped["effort"] == "low"
    assert dumped["profileId"] == "profile:claude-default"

def test_serialize_execution_falls_back_to_resolved_model_alias() -> None:
    """When `params['model']` is missing, the resolvedModel alias should populate
    both `model` and `resolvedModel` so the workflow detail UI displays consistently."""
    record = _build_execution_record(state=MoonMindWorkflowState.EXECUTING)
    record.parameters = {
        "targetRuntime": "codex_cli",
        "resolvedModel": "gpt-5-codex",
        "modelSource": "runtime_default",
    }

    payload = _serialize_execution(record)
    dumped = payload.model_dump(by_alias=True)

    assert dumped["model"] == "gpt-5-codex"
    assert dumped["resolvedModel"] == "gpt-5-codex"
    assert dumped["modelSource"] == "runtime_default"

def test_serialize_execution_falls_back_to_requested_model_when_resolved_missing() -> None:
    """If only the user-requested model is recorded, surface it on the detail
    page so the Model fact is rendered consistently."""
    record = _build_execution_record(state=MoonMindWorkflowState.EXECUTING)
    record.parameters = {
        "targetRuntime": "codex_cli",
        "requestedModel": "gpt-5-codex",
    }

    payload = _serialize_execution(record)
    dumped = payload.model_dump(by_alias=True)

    assert dumped["model"] == "gpt-5-codex"
    assert dumped["resolvedModel"] == "gpt-5-codex"
    assert dumped["requestedModel"] == "gpt-5-codex"

def test_serialize_execution_surfaces_task_template_slug_as_primary_skill() -> None:
    record = _build_execution_record(
        state=MoonMindWorkflowState.WAITING_ON_DEPENDENCIES
    )
    record.parameters = {
        "targetRuntime": "codex_cli",
        "workflow": {
            "title": "Run Jira Orchestrate for MM-501",
            "instructions": "Use the existing Jira Orchestrate workflow.",
            "taskTemplate": {
                "slug": "jira-orchestrate",
            },
        },
    }

    payload = _serialize_execution(record)
    dumped = payload.model_dump(by_alias=True)

    assert dumped["targetSkill"] == "jira-orchestrate"
    assert dumped["taskSkills"] == ["jira-orchestrate"]
    assert dumped["skillRuntime"]["selectedSkills"] == ["jira-orchestrate"]

def test_serialize_execution_prefers_preset_slug_over_child_skill_display() -> None:
    record = _build_execution_record(state=MoonMindWorkflowState.EXECUTING)
    record.parameters = {
        "targetRuntime": "codex_cli",
        "workflow": {
            "instructions": "Run Jira Implement for MM-901.",
            "taskTemplate": {
                "slug": "jira-implement",
            },
            "tool": {
                "type": "skill",
                "name": "jira-issue-updater",
            },
            "skill": {
                "id": "jira-issue-updater",
                "args": {},
            },
            "appliedStepTemplates": [
                {
                    "slug": "jira-implement",
                    "stepIds": ["tpl:jira-implement:08"],
                }
            ],
            "steps": [
                {
                    "id": "tpl:jira-implement:08",
                    "title": "Finalize Jira status",
                    "instructions": "Update Jira with implementation status.",
                    "skill": {
                        "id": "jira-issue-updater",
                        "args": {},
                    },
                }
            ],
        },
    }

    payload = _serialize_execution(record)
    dumped = payload.model_dump(by_alias=True)

    assert dumped["targetSkill"] == "jira-implement"
    assert dumped["taskSkills"] == ["jira-implement"]
    assert dumped["skillRuntime"]["selectedSkills"] == ["jira-implement"]

def test_serialize_execution_surfaces_applied_template_slug_as_primary_skill() -> None:
    record = _build_execution_record(state=MoonMindWorkflowState.EXECUTING)
    record.parameters = {
        "targetRuntime": "codex_cli",
        "workflow": {
            "instructions": "Run the applied preset.",
            "appliedStepTemplates": [
                {
                    "slug": "jira-orchestrate",
                    "stepIds": ["tpl:jira-orchestrate"],
                }
            ],
        },
    }

    payload = _serialize_execution(record)
    dumped = payload.model_dump(by_alias=True)

    assert dumped["targetSkill"] == "jira-orchestrate"
    assert dumped["taskSkills"] == ["jira-orchestrate"]

def test_serialize_execution_uses_latest_applied_template_as_primary_skill() -> None:
    record = _build_execution_record(state=MoonMindWorkflowState.EXECUTING)
    record.parameters = {
        "targetRuntime": "codex_cli",
        "workflow": {
            "instructions": "Run the latest applied preset.",
            "appliedStepTemplates": [
                {
                    "slug": "initial-preset",
                    "stepIds": ["tpl:initial-preset"],
                },
                {
                    "slug": "latest-preset",
                    "stepIds": ["tpl:latest-preset"],
                },
            ],
        },
    }

    payload = _serialize_execution(record)
    dumped = payload.model_dump(by_alias=True)

    assert dumped["targetSkill"] == "latest-preset"
    assert dumped["taskSkills"] == ["latest-preset"]
    assert dumped["skillRuntime"]["selectedSkills"] == ["latest-preset"]

def test_serialize_execution_surfaces_compact_skill_runtime_metadata() -> None:
    record = _build_execution_record(state=MoonMindWorkflowState.EXECUTING)
    record.parameters = {
        "resolvedSkillsetRef": "artifact:resolved-skills-1",
        "workflow": {
            "instructions": "Inspect skill runtime evidence.",
            "skills": {
                "sets": ["operator-default"],
                "include": [{"name": "pr-resolver", "version": "1.2.0"}],
                "materializationMode": "hybrid",
            },
        },
        "skillsMaterialized": {
            "activeSkills": ["pr-resolver"],
            "skills": [
                {
                    "name": "pr-resolver",
                    "version": "1.2.0",
                    "source_kind": "deployment",
                    "content_ref": "artifact:skill-body-1",
                    "content_digest": "sha256:abc",
                    "body": "FULL SKILL BODY SHOULD NOT LEAK",
                }
            ],
            "materializationMode": "hybrid",
            "visiblePath": ".agents/skills",
            "backingPath": "../skills_active",
            "readOnly": True,
            "manifestPath": "artifact:manifest-1",
            "promptIndexRef": "artifact:prompt-index-1",
            "activationSummaryRef": "artifact:activation-summary-1",
        },
    }

    payload = _serialize_execution(record)
    dumped = payload.model_dump(by_alias=True)

    assert dumped["taskSkills"] == ["operator-default", "pr-resolver"]
    skill_runtime = dumped["skillRuntime"]
    assert skill_runtime["resolvedSkillsetRef"] == "artifact:resolved-skills-1"
    assert skill_runtime["selectedSkills"] == ["pr-resolver"]
    assert skill_runtime["selectedEvidence"][0] == {
        "name": "pr-resolver",
        "sourceKind": "deployment",
        "sourcePath": None,
        "contentRef": "artifact:skill-body-1",
        "contentDigest": "sha256:abc",
    }
    assert "selectedVersions" not in skill_runtime
    assert skill_runtime["sourceProvenance"][0] == {
        "name": "pr-resolver",
        "sourceKind": "deployment",
        "sourcePath": None,
    }
    assert skill_runtime["materializationMode"] == "hybrid"
    assert skill_runtime["visiblePath"] == ".agents/skills"
    assert skill_runtime["backingPath"] == "../skills_active"
    assert skill_runtime["readOnly"] is True
    assert skill_runtime["manifestRef"] == "artifact:manifest-1"
    assert skill_runtime["promptIndexRef"] == "artifact:prompt-index-1"
    assert skill_runtime["activationSummaryRef"] == "artifact:activation-summary-1"
    assert skill_runtime["lifecycleIntent"] == {
        "source": "execution",
        "selectors": ["operator-default", "pr-resolver"],
        "resolvedSkillsetRef": "artifact:resolved-skills-1",
        "resolutionMode": "snapshot-reuse",
        "explanation": "Execution reuses the resolved skill snapshot unless explicit re-resolution is requested.",
    }
    assert "FULL SKILL BODY SHOULD NOT LEAK" not in str(dumped["skillRuntime"])

def test_serialize_execution_preserves_direct_skill_source_provenance() -> None:
    record = _build_execution_record(state=MoonMindWorkflowState.EXECUTING)
    record.parameters = {
        "workflow": {"instructions": "Inspect skill runtime evidence."},
        "skillsMaterialized": {
            "selectedSkills": ["pr-resolver", "fix-ci"],
            "selectedVersions": [
                {"name": "pr-resolver", "version": "1.2.0"},
                {
                    "name": "fix-ci",
                    "version": "2",
                    "source_kind": "deployment",
                    "source_path": ".agents/skills/fix-ci",
                },
            ],
            "sourceProvenance": [
                {
                    "name": "pr-resolver",
                    "sourceKind": "repo",
                    "sourcePath": ".agents/skills/pr-resolver",
                }
            ],
        },
    }

    payload = _serialize_execution(record).model_dump(by_alias=True)

    assert payload["skillRuntime"]["sourceProvenance"] == [
        {
            "name": "pr-resolver",
            "sourceKind": "repo",
            "sourcePath": ".agents/skills/pr-resolver",
        },
        {
            "name": "fix-ci",
            "sourceKind": "deployment",
            "sourcePath": ".agents/skills/fix-ci",
        },
    ]


def test_serialize_execution_handles_missing_skill_materialization_metadata() -> None:
    record = _build_execution_record(state=MoonMindWorkflowState.EXECUTING)
    record.parameters = {
        "workflow": {
            "instructions": "Inspect skill runtime evidence.",
            "skills": {"sets": ["operator-default"]},
        },
        "skillRuntime": None,
        "skillsMaterialized": None,
    }

    payload = _serialize_execution(record).model_dump(by_alias=True)

    assert payload["taskSkills"] == ["operator-default"]
    assert payload["skillRuntime"]["selectedSkills"] == ["operator-default"]
    assert payload["skillRuntime"]["selectedEvidence"] == []
    assert payload["skillRuntime"]["sourceProvenance"] == []


def test_serialize_execution_accepts_snake_case_skill_materialization_metadata() -> None:
    record = _build_execution_record(state=MoonMindWorkflowState.EXECUTING)
    record.parameters = {
        "workflow": {
            "instructions": "Inspect skill runtime evidence.",
            "skills": {"materialization_mode": "hybrid"},
        },
        "skillsMaterialized": {
            "activeSkills": ["pr-resolver"],
            "visible_path": ".agents/skills",
            "backing_path": "../skills_active",
            "read_only": False,
            "manifest_ref": "artifact:manifest-1",
            "prompt_index_ref": "artifact:prompt-index-1",
            "activation_summary_ref": "artifact:activation-summary-1",
        },
    }

    payload = _serialize_execution(record).model_dump(by_alias=True)
    skill_runtime = payload["skillRuntime"]

    assert skill_runtime["materializationMode"] == "hybrid"
    assert skill_runtime["visiblePath"] == ".agents/skills"
    assert skill_runtime["backingPath"] == "../skills_active"
    assert skill_runtime["readOnly"] is False
    assert skill_runtime["manifestRef"] == "artifact:manifest-1"
    assert skill_runtime["promptIndexRef"] == "artifact:prompt-index-1"
    assert skill_runtime["activationSummaryRef"] == "artifact:activation-summary-1"

def test_serialize_execution_surfaces_skill_lifecycle_intent_for_schedule_defaults() -> None:
    record = _build_execution_record(state=MoonMindWorkflowState.SCHEDULED)
    record.parameters = {
        "workflow": {
            "instructions": "Run this later.",
            "skills": {"sets": ["nightly"], "materializationMode": "hybrid"},
        },
        "skillLifecycleIntent": {
            "source": "schedule",
            "resolutionMode": "selector-based",
            "explanation": "Scheduled run resolves selected skills when it starts.",
        },
    }

    payload = _serialize_execution(record).model_dump(by_alias=True)

    lifecycle = payload["skillRuntime"]["lifecycleIntent"]
    assert lifecycle["source"] == "schedule"
    assert lifecycle["selectors"] == ["nightly"]
    assert lifecycle["resolutionMode"] == "selector-based"
    assert lifecycle["explanation"] == "Scheduled run resolves selected skills when it starts."

def test_serialize_execution_marks_lifecycle_defaults_as_inherited_defaults() -> None:
    record = _build_execution_record(state=MoonMindWorkflowState.SCHEDULED)
    record.parameters = {
        "workflow": {"instructions": "Run this later."},
        "skillLifecycleIntent": {"source": "schedule"},
    }

    payload = _serialize_execution(record).model_dump(by_alias=True)

    lifecycle = payload["skillRuntime"]["lifecycleIntent"]
    assert lifecycle["source"] == "schedule"
    assert lifecycle["selectors"] == []
    assert lifecycle["resolvedSkillsetRef"] is None
    assert lifecycle["resolutionMode"] == "inherited-defaults"
    assert lifecycle["explanation"] == "Execution inherits deployment skill defaults explicitly."

def test_serialize_execution_ignores_stale_waiting_reason_for_executing_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record = _build_execution_record(state=MoonMindWorkflowState.EXECUTING)
    record.memo = {
        "title": "Temporal task",
        "summary": "Launching agent...",
        "waiting_reason": "provider_profile_slot",
    }
    record.waiting_reason = None
    monkeypatch.setattr(settings.temporal_dashboard, "debug_fields_enabled", True)

    payload = _serialize_execution(
        record,
        user=SimpleNamespace(is_superuser=True, id=record.owner_id),
    )

    assert payload.state == "executing"
    assert payload.waiting_reason is None
    assert payload.debug_fields is not None
    assert payload.debug_fields.waiting_reason is None

def test_serialize_execution_surfaces_agent_run_id_from_memo() -> None:
    record = SimpleNamespace(
        close_status=None,
        search_attributes={"mm_entry": "run"},
        memo={"title": "Agent run", "summary": "OK", "agentRunId": "6f8b6bf7-6e0c-4d71-9b08-18d489f17a8d"},
        owner_id="user-1",
        entry="run",
        workflow_type=SimpleNamespace(value="MoonMind.UserWorkflow"),
        state=MoonMindWorkflowState.EXECUTING,
        workflow_id="mm:agent-run-1",
        namespace="moonmind",
        run_id="temporal-run-1",
        artifact_refs=[],
        created_at="2026-03-19T00:00:00Z",
        started_at="2026-03-19T00:00:00Z",
        updated_at="2026-03-19T00:00:00Z",
        closed_at=None,
        integration_state=None,
        parameters={},
        paused=False,
        waiting_reason=None,
        attention_required=False,
    )

    payload = _serialize_execution(record)

    assert payload.agent_run_id == "6f8b6bf7-6e0c-4d71-9b08-18d489f17a8d"
    dumped = payload.model_dump(by_alias=True)
    assert "task" + "RunId" not in dumped
    assert dumped["agentRunId"] == "6f8b6bf7-6e0c-4d71-9b08-18d489f17a8d"

def test_serialize_execution_surfaces_dependency_metadata() -> None:
    record = SimpleNamespace(
        close_status=None,
        search_attributes={"mm_entry": "run"},
        memo={
            "title": "Dependent task",
            "summary": "Waiting on dependencies.",
            "depends_on": ["mm:dep-1", "mm:dep-2"],
            "has_dependencies": True,
            "dependency_wait_occurred": True,
            "dependency_wait_duration_ms": 1500,
            "dependency_resolution": "success",
        },
        owner_id="user-1",
        entry="run",
        workflow_type=SimpleNamespace(value="MoonMind.UserWorkflow"),
        state=MoonMindWorkflowState.WAITING_ON_DEPENDENCIES,
        workflow_id="mm:task-deps-1",
        namespace="moonmind",
        run_id="temporal-run-1",
        artifact_refs=[],
        created_at="2026-03-19T00:00:00Z",
        started_at="2026-03-19T00:00:00Z",
        updated_at="2026-03-19T00:00:00Z",
        closed_at=None,
        integration_state=None,
        parameters={"workflow": {"dependsOn": ["mm:dep-1", "mm:dep-2"]}},
        paused=False,
        waiting_reason=None,
        attention_required=False,
    )

    payload = _serialize_execution(record)

    dumped = payload.model_dump(by_alias=True)
    assert dumped["dependsOn"] == ["mm:dep-1", "mm:dep-2"]
    assert dumped["hasDependencies"] is True
    assert dumped["dependencyWaitOccurred"] is True
    assert dumped["dependencyWaitDurationMs"] == 1500
    assert dumped["dependencyResolution"] == "success"
    assert dumped["failedDependencyId"] is None


@pytest.mark.parametrize(
    "state,resolution,expected_live",
    [
        (MoonMindWorkflowState.WAITING_ON_DEPENDENCIES, "not_applicable", True),
        (MoonMindWorkflowState.WAITING_ON_DEPENDENCIES, "satisfied", False),
        (MoonMindWorkflowState.EXECUTING, "not_applicable", False),
    ],
)
def test_serialize_execution_derives_open_dependency_wait_duration(
    state, resolution, expected_live
) -> None:
    """The workflow republishes waitDurationMs only when the gate changes."""
    started = datetime.now(UTC) - timedelta(hours=3)
    record = SimpleNamespace(
        close_status=None,
        search_attributes={"mm_entry": "run"},
        memo={
            "title": "Dependent task",
            "summary": "Waiting on 1 prerequisite execution(s).",
            "dependencies": {
                "declaredIds": ["mm:dep-1"],
                "waited": True,
                "waitDurationMs": 0,
                "waitStartedAt": started.isoformat().replace("+00:00", "Z"),
                "resolution": resolution,
                "failedDependencyId": None,
                "outcomes": [],
            },
        },
        owner_id="user-1",
        entry="run",
        workflow_type=SimpleNamespace(value="MoonMind.UserWorkflow"),
        state=state,
        workflow_id="mm:task-deps-live",
        namespace="moonmind",
        run_id="temporal-run-1",
        artifact_refs=[],
        created_at="2026-03-19T00:00:00Z",
        started_at="2026-03-19T00:00:00Z",
        updated_at="2026-03-19T00:00:00Z",
        closed_at=None,
        integration_state=None,
        parameters={"workflow": {"dependsOn": ["mm:dep-1"]}},
        paused=False,
        waiting_reason=None,
        attention_required=False,
    )

    duration = _serialize_execution(record).model_dump(by_alias=True)[
        "dependencyWaitDurationMs"
    ]

    if expected_live:
        assert 3 * 3600 * 1000 <= duration < 4 * 3600 * 1000
    else:
        assert duration == 0


def test_serialize_execution_repository_ignores_mapping_values_and_uses_first_scalar() -> None:
    record = SimpleNamespace(
        close_status=None,
        search_attributes={"mm_entry": "run"},
        memo={
            "title": "Repo test",
            "summary": "OK",
            "repository": {"owner": "Moon", "name": "Mind"},
        },
        owner_id="user-1",
        entry="run",
        workflow_type=SimpleNamespace(value="MoonMind.UserWorkflow"),
        state=MoonMindWorkflowState.EXECUTING,
        workflow_id="mm:repo-1",
        namespace="moonmind",
        run_id="run-1",
        artifact_refs=[],
        created_at="2026-03-31T00:00:00Z",
        started_at="2026-03-31T00:00:00Z",
        updated_at="2026-03-31T00:00:00Z",
        closed_at=None,
        integration_state=None,
        parameters={"repository": ["Moon/Mind", "Ignored/Repo"]},
        paused=False,
        waiting_reason=None,
        attention_required=False,
    )

    payload = _serialize_execution(record)

    assert payload.repository == "Moon/Mind"
    dumped = payload.model_dump(by_alias=True)
    assert dumped["repository"] == "Moon/Mind"

def test_describe_execution_exposes_workflow_and_run_identity() -> None:
    for test_client, service in _client_with_service():
        service.describe_execution.return_value = _build_execution_record()

        response = test_client.get("/api/executions/mm:wf-1")

        assert response.status_code == 200
        payload = response.json()
        assert payload["workflowId"] == "mm:wf-1"
        assert "taskId" not in payload
        assert payload["runId"] == "run-2"
        assert "temporalRunId" not in payload
        assert payload["latestRunView"] is True
        assert payload["continueAsNewCause"] == "manual_rerun"
        assert payload["stepsHref"] == "/api/executions/mm:wf-1/steps"

def test_describe_execution_projects_recorded_runtime_provider_target() -> None:
    """MoonLadderStudios/MoonMind#3833: Workflow Detail shows the frozen path.

    In-flight executions admitted before the contract existed simply omit the
    recorded target, so the projection reports ``None`` rather than failing.
    """

    frozen = {
        "policyVersion": "moonmind.omnigent-runtime-provider-rollout/v1",
        "policyGeneration": 1,
        "combinationKey": (
            "omnigent-runtime-provider-combination:sha256:" + "e" * 64
        ),
        "targetId": "codex.generic-omnigent",
        "pathClass": "generic_omnigent",
        "state": "new_work_default",
        "ruleGeneration": 3,
        "reasonCode": "rollout_new_work_default",
    }
    for test_client, service in _client_with_service():
        record = _build_execution_record()
        record.parameters = {
            **dict(record.parameters or {}),
            "runtimeProviderTarget": frozen,
        }
        service.describe_execution.return_value = record

        response = test_client.get("/api/executions/mm:wf-1")

        assert response.status_code == 200
        assert response.json()["omnigentRuntimeProviderTarget"] == frozen

    for test_client, service in _client_with_service():
        service.describe_execution.return_value = _build_execution_record()

        response = test_client.get("/api/executions/mm:wf-1")

        assert response.status_code == 200
        assert response.json()["omnigentRuntimeProviderTarget"] is None


def test_describe_execution_includes_latest_run_progress() -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    mock_service.describe_execution.return_value = _build_execution_record()
    app.dependency_overrides[_get_service] = lambda: mock_service
    _override_query_client(
        app,
        progress={
            "total": 3,
            "pending": 0,
            "ready": 1,
            "executing": 1,
            "awaitingExternal": 0,
            "reviewing": 0,
            "completed": 1,
            "failed": 0,
            "skipped": 0,
            "canceled": 0,
            "currentStepTitle": "Run tests",
            "updatedAt": "2026-04-08T12:00:00Z",
        },
    )
    _override_user_dependencies(app, is_superuser=True)

    with TestClient(app) as test_client:
        response = test_client.get("/api/executions/mm:wf-1")

    assert response.status_code == 200
    payload = response.json()
    assert payload["stepsHref"] == "/api/executions/mm:wf-1/steps"
    assert payload["progress"] == {
        "total": 3,
        "pending": 0,
        "ready": 1,
        "executing": 1,
        "awaitingExternal": 0,
        "reviewing": 0,
        "completed": 1,
        "failed": 0,
        "skipped": 0,
        "canceled": 0,
        "currentStepTitle": "Run tests",
        "updatedAt": "2026-04-08T12:00:00Z",
    }

def test_describe_execution_includes_live_merge_automation_summary() -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    record = _build_execution_record()
    record.parameters = {
        "publishMode": "pr",
        "mergeAutomation": {"enabled": True},
    }
    record.memo = {
        **record.memo,
        "merge_automation": {
            "enabled": True,
            "status": "awaiting_child",
            "childWorkflowId": "merge-automation:mm:wf-1:pr:1614:head:abc123",
        },
    }
    mock_service.describe_execution.return_value = record
    app.dependency_overrides[_get_service] = lambda: mock_service
    _override_query_client(
        app,
        progress={
            "total": 1,
            "pending": 0,
            "ready": 0,
            "executing": 0,
            "awaitingExternal": 1,
            "reviewing": 0,
            "completed": 0,
            "failed": 0,
            "skipped": 0,
            "canceled": 0,
            "currentStepTitle": None,
            "updatedAt": "2026-04-08T12:00:00Z",
        },
        summary={
            "status": "waiting",
            "prNumber": 1614,
            "prUrl": "https://github.com/MoonLadderStudios/MoonMind/pull/1614",
            "latestHeadSha": "abc123",
            "blockers": [
                {
                    "kind": "checks_failed",
                    "summary": "Required checks are failing.",
                    "source": "github",
                    "retryable": True,
                }
            ],
            "resolverChildWorkflowIds": [
                "resolver:mm:wf-1:pr:1614:head:abc123:1"
            ],
            "artifactRefs": {
                "gateSnapshots": ["gate-artifact"],
                "resolverAttempts": None,
            },
        },
        ledger={
            "workflowId": "resolver:mm:wf-1:pr:1614:head:abc123:1",
            "runId": "resolver-run",
            "runScope": "latest",
            "steps": [
                {
                    "logicalStepId": "node-1",
                    "order": 1,
                    "title": "codex_cli",
                    "tool": {"type": "agent_runtime", "name": "codex_cli"},
                    "dependsOn": [],
                    "status": "executing",
                    "attempt": 1,
                    "updatedAt": "2026-04-08T12:00:00Z",
                    "refs": {"agentRunId": "resolver-agent-run"},
                    "artifacts": {},
                    "checks": [],
                }
            ],
        },
    )
    _override_user_dependencies(app, is_superuser=True)

    with TestClient(app) as test_client:
        response = test_client.get("/api/executions/mm:wf-1")

    assert response.status_code == 200
    merge_automation = response.json()["mergeAutomation"]
    assert merge_automation["workflowId"] == "merge-automation:mm:wf-1:pr:1614:head:abc123"
    assert merge_automation["status"] == "waiting"
    assert merge_automation["blockers"][0]["summary"] == "Required checks are failing."
    assert merge_automation["artifactRefs"]["gateSnapshots"] == ["gate-artifact"]
    assert merge_automation["artifactRefs"]["resolverAttempts"] == []
    assert merge_automation["resolverChildren"] == [
        {
            "workflowId": "resolver:mm:wf-1:pr:1614:head:abc123:1",
            "agentRunId": "resolver-agent-run",
            "status": "executing",
            "detailHref": (
                "/workflows/resolver%3Amm%3Awf-1%3Apr%3A1614%3Ahead%3Aabc123%3A1"
                "?source=temporal"
            ),
        }
    ]

def test_describe_execution_queries_resolver_children_concurrently() -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    record = _build_execution_record()
    record.parameters = {
        "publishMode": "pr",
        "mergeAutomation": {"enabled": True},
    }
    record.memo = {
        **record.memo,
        "merge_automation": {
            "enabled": True,
            "status": "awaiting_child",
            "childWorkflowId": "merge-automation:mm:wf-1:pr:1614:head:abc123",
        },
    }
    mock_service.describe_execution.return_value = record
    app.dependency_overrides[_get_service] = lambda: mock_service
    resolver_ids = [
        "resolver:mm:wf-1:pr:1614:head:abc123:1",
        "resolver:mm:wf-1:pr:1614:head:abc123:2",
        "resolver:mm:wf-1:pr:1614:head:abc123:3",
    ]
    _override_query_client(
        app,
        progress={"total": 1},
        summary={
            "status": "waiting",
            "resolverChildWorkflowIds": resolver_ids,
        },
    )
    _override_user_dependencies(app, is_superuser=True)

    started: list[str] = []
    all_started = asyncio.Event()

    async def fake_child_observability(
        *,
        temporal_client,
        workflow_id: str,
    ) -> ExecutionMergeAutomationResolverChildModel:
        started.append(workflow_id)
        if len(started) == len(resolver_ids):
            all_started.set()
        await asyncio.wait_for(all_started.wait(), timeout=1)
        return ExecutionMergeAutomationResolverChildModel(
            workflow_id=workflow_id,
            status="executing",
            detail_href=f"/workflows/{workflow_id}",
        )

    with patch(
        "api_service.api.routers.executions._resolver_child_observability",
        side_effect=fake_child_observability,
    ):
        with TestClient(app) as test_client:
            response = test_client.get("/api/executions/mm:wf-1")

    assert response.status_code == 200
    assert started == resolver_ids
    assert [
        child["workflowId"]
        for child in response.json()["mergeAutomation"]["resolverChildren"]
    ] == resolver_ids

def test_describe_execution_prefers_progress_query_run_id_when_newer_latest_run() -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    mock_service.describe_execution.return_value = _build_execution_record()
    app.dependency_overrides[_get_service] = lambda: mock_service
    _override_query_client(
        app,
        progress={
            "runId": "run-99",
            "total": 3,
            "pending": 0,
            "ready": 1,
            "executing": 1,
            "awaitingExternal": 0,
            "reviewing": 0,
            "completed": 1,
            "failed": 0,
            "skipped": 0,
            "canceled": 0,
            "currentStepTitle": "Run tests",
            "updatedAt": "2026-04-08T12:00:00Z",
        },
    )
    _override_user_dependencies(app, is_superuser=True)

    with TestClient(app) as test_client:
        response = test_client.get("/api/executions/mm:wf-1")

    assert response.status_code == 200
    payload = response.json()
    assert payload["runId"] == "run-99"
    assert "temporalRunId" not in payload
    assert payload["progress"] == {
        "total": 3,
        "pending": 0,
        "ready": 1,
        "executing": 1,
        "awaitingExternal": 0,
        "reviewing": 0,
        "completed": 1,
        "failed": 0,
        "skipped": 0,
        "canceled": 0,
        "currentStepTitle": "Run tests",
        "updatedAt": "2026-04-08T12:00:00Z",
    }
    assert "runId" not in payload["progress"]

def test_describe_execution_leaves_progress_null_when_query_fails() -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    mock_service.describe_execution.return_value = _build_execution_record()
    app.dependency_overrides[_get_service] = lambda: mock_service
    _override_query_client(app, error=RuntimeError("query unavailable"))
    _override_user_dependencies(app, is_superuser=True)

    with TestClient(app) as test_client:
        response = test_client.get("/api/executions/mm:wf-1")

    assert response.status_code == 200
    payload = response.json()
    assert payload["stepsHref"] == "/api/executions/mm:wf-1/steps"
    assert payload["progress"] is None

def test_describe_execution_bounds_slow_live_progress_query(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    mock_service.describe_execution.return_value = _build_execution_record()
    app.dependency_overrides[_get_service] = lambda: mock_service
    _override_query_client(
        app,
        progress={"total": 99},
    )
    _override_user_dependencies(app, is_superuser=True)
    monkeypatch.setattr(
        settings.temporal_dashboard,
        "live_query_timeout_seconds",
        0.01,
    )
    monkeypatch.setattr(
        "api_service.core.sync.fetch_and_sync_execution",
        AsyncMock(),
    )
    observed_timeouts: list[float] = []

    async def fail_fast_timeout(awaitable, *, timeout: float):
        observed_timeouts.append(timeout)
        awaitable.close()
        raise TimeoutError

    with (
        patch(
            "api_service.api.routers.executions.asyncio.wait_for",
            side_effect=fail_fast_timeout,
        ),
        patch(
            "api_service.api.routers.executions._hydrate_execution_report_projection",
            new_callable=AsyncMock,
            side_effect=lambda execution, **_kwargs: execution,
        ),
        patch(
            "api_service.api.routers.executions._resolve_agent_run_ids_from_managed_store",
            return_value={},
        ),
        TestClient(app) as test_client,
    ):
        response = test_client.get("/api/executions/mm:wf-1")

    assert response.status_code == 200
    assert observed_timeouts == [0.01]
    assert response.json()["progress"] is None

def test_describe_execution_skips_live_progress_query_for_terminal_runs() -> None:
    from api_service.db.models import TemporalExecutionCloseStatus

    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    record = _build_execution_record(state=MoonMindWorkflowState.FAILED)
    record.close_status = TemporalExecutionCloseStatus.FAILED
    mock_service.describe_execution.return_value = record
    app.dependency_overrides[_get_service] = lambda: mock_service
    _override_query_client(
        app,
        progress={
            "total": 99,
            "failed": 99,
        },
    )
    _override_user_dependencies(app, is_superuser=True)

    async def passthrough_report_projection(execution, **_kwargs):
        return execution

    with (
        patch(
            "api_service.api.routers.executions._load_execution_progress",
            new_callable=AsyncMock,
        ) as load_progress,
        patch(
            "api_service.api.routers.executions._enrich_execution_merge_automation",
            new_callable=AsyncMock,
            side_effect=lambda execution, **_kwargs: execution,
        ) as enrich_merge_automation,
        patch(
            "api_service.api.routers.executions._hydrate_execution_report_projection",
            side_effect=passthrough_report_projection,
        ),
        TestClient(app) as test_client,
    ):
        response = test_client.get("/api/executions/mm:wf-1")

    assert response.status_code == 200
    payload = response.json()
    assert payload["temporalStatus"] == "failed"
    assert payload["closeStatus"] == "failed"
    assert payload["progress"] is None
    load_progress.assert_not_awaited()
    enrich_merge_automation.assert_awaited_once()

def test_describe_execution_steps_href_uses_fixed_steps_route(monkeypatch) -> None:
    monkeypatch.setenv(
        "TEMPORAL_DASHBOARD_DETAIL_ENDPOINT", "/gateway/api/executions/{workflowId}"
    )
    payload = _serialize_execution(_build_execution_record()).model_dump(by_alias=True)
    assert payload["stepsHref"] == "/api/executions/mm:wf-1/steps"

def test_describe_execution_does_not_query_progress_for_manifest_workflows() -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    mock_service.describe_execution.return_value = _build_execution_record(
        workflow_type=TemporalWorkflowType.MANIFEST_INGEST
    )
    app.dependency_overrides[_get_service] = lambda: mock_service
    query_client = _override_query_client(app, progress={"total": 99})
    _override_user_dependencies(app, is_superuser=True)

    with TestClient(app) as test_client:
        response = test_client.get("/api/executions/mm:wf-1")

    assert response.status_code == 200
    payload = response.json()
    assert payload["progress"] is None
    assert payload["stepsHref"] is None
    assert query_client.get_workflow_handle.call_count <= 1

def test_get_execution_steps_returns_latest_run_ledger() -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    mock_service.describe_execution.return_value = _build_execution_record()
    app.dependency_overrides[_get_service] = lambda: mock_service
    _override_query_client(
        app,
        ledger={
            "workflowId": "mm:wf-1",
            "runId": "run-99",
            "runScope": "latest",
            "steps": [
                {
                    "logicalStepId": "run-tests",
                    "order": 1,
                    "title": "Run tests",
                    "tool": {"type": "skill", "name": "repo.run_tests"},
                    "dependsOn": [],
                    "status": "executing",
                    "waitingReason": None,
                    "attentionRequired": False,
                    "attempt": 2,
                    "startedAt": "2026-04-08T12:00:00Z",
                    "updatedAt": "2026-04-08T12:01:00Z",
                    "summary": "Running pytest",
                    "checks": [],
                    "refs": {
                        "childWorkflowId": None,
                        "childRunId": None,
                        "agentRunId": "agent-run-1",
                    },
                    "artifacts": {
                        "outputSummary": None,
                        "outputPrimary": None,
                        "runtimeStdout": "artifact://stdout",
                        "runtimeStderr": None,
                        "runtimeMergedLogs": None,
                        "runtimeDiagnostics": None,
                        "providerSnapshot": None,
                    },
                    "workload": {
                        "agentRunId": "agent-run-1",
                        "stepId": "run-tests",
                        "attempt": 2,
                        "toolName": "container.run_workload",
                        "profileId": "local-python",
                        "imageRef": "python:3.12-slim",
                        "status": "completed",
                        "exitCode": 0,
                        "durationSeconds": 8.5,
                        "sessionContext": {
                            "sessionId": "session-1",
                            "sessionEpoch": 4,
                        },
                    },
                    "lastError": None,
                }
            ],
        },
    )
    _override_user_dependencies(app, is_superuser=True)

    with TestClient(app) as test_client:
        response = test_client.get("/api/executions/mm:wf-1/steps")

    assert response.status_code == 200
    payload = response.json()
    assert payload["workflowId"] == "mm:wf-1"
    assert payload["runId"] == "run-99"
    assert payload["runScope"] == "latest"
    assert payload["steps"][0]["executionOrdinal"] == 2
    assert "task" + "RunId" not in payload["steps"][0]["refs"]
    assert "task" + "RunId" not in payload["steps"][0]["workload"]
    assert payload["steps"][0]["refs"]["agentRunId"] == "agent-run-1"
    assert payload["steps"][0]["workload"]["agentRunId"] == "agent-run-1"
    assert payload["steps"][0]["workload"]["profileId"] == "local-python"
    assert payload["steps"][0]["workload"]["imageRef"] == "python:3.12-slim"
    assert payload["steps"][0]["workload"]["sessionContext"] == {
        "sessionId": "session-1",
        "sessionEpoch": 4,
    }
    assert payload["steps"][0]["timing"] == {
        "startedAt": "2026-04-08T12:00:00Z",
        "endedAt": None,
        "durationMs": None,
        "elapsedMs": 60000,
        "serverNow": "2026-04-08T12:01:00Z",
        "precision": "live",
        "preserved": False,
    }

def test_get_execution_steps_surfaces_accepted_agent_run_progress(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The steps endpoint surfaces the active child's progress (#1088 R1).

    Producer-to-parent-to-Step/API journey against the candidate: a real
    projection payload (built through ``build_progress_projection``) is
    delivered to the real parent ``agent_run_progress`` signal handler,
    the owning ledger row is read back through the real
    ``get_step_ledger``/``get_progress`` queries, and that query payload
    is served through ``GET /api/executions/{id}/steps``
    (``_load_execution_step_ledger`` enrichment + validation). The
    dashboard fetches this same endpoint (see
    ``frontend/src/entrypoints/workflow-detail.test.tsx`` step-ledger
    cases, which mock ``/api/executions/test-123/steps``).
    """
    from datetime import timezone as _timezone

    from temporalio import workflow as _temporal_workflow

    from moonmind.schemas.agent_run_progress import (
        AGENT_RUN_PROGRESS_PATCH_ID,
        build_progress_projection,
    )
    from moonmind.workflows.temporal.step_ledger import build_initial_step_rows
    from moonmind.workflows.temporal.workflows.run import (
        RUN_DEFENSIVE_SLOT_RELEASE_ON_CHILD_TERMINAL_PATCH,
        RUN_REAL_STARTED_AT_PATCH,
        MoonMindUserWorkflow,
    )

    child_wf = "child-wf-api-1"
    now = datetime(2026, 9, 5, 12, 0, tzinfo=_timezone.utc)

    parent = MoonMindUserWorkflow()
    parent._update_search_attributes = lambda: None  # noqa: E731
    parent._update_memo = lambda: None  # noqa: E731
    parent._active_agent_child_workflow_id = child_wf

    monkeypatch.setattr(
        _temporal_workflow,
        "patched",
        lambda patch_id: patch_id
        in {
            AGENT_RUN_PROGRESS_PATCH_ID,
            RUN_DEFENSIVE_SLOT_RELEASE_ON_CHILD_TERMINAL_PATCH,
            RUN_REAL_STARTED_AT_PATCH,
        },
    )
    monkeypatch.setattr(_temporal_workflow, "now", lambda: now)
    monkeypatch.setattr(
        _temporal_workflow, "deprecate_patch", lambda _patch_id: None
    )
    monkeypatch.setattr(
        _temporal_workflow,
        "info",
        lambda: SimpleNamespace(workflow_id="mm:wf-1", run_id="run-99"),
    )

    parent._step_ledger_rows = build_initial_step_rows(
        ordered_nodes=[
            {
                "id": "step-1",
                "title": "agent step",
                "tool": {"name": "agent"},
            },
        ],
        dependency_map={},
        updated_at=now,
    )
    parent._rebuild_step_ledger_index()
    parent._mark_step_waiting(
        "step-1",
        status="awaiting_external",
        updated_at=now,
        waiting_reason="Awaiting child workflow progress",
        summary="Awaiting child workflow",
        refs={"childWorkflowId": child_wf},
    )

    def _payload(**overrides: object) -> dict[str, Any]:
        fields: dict[str, Any] = {
            "agent_run_workflow_id": child_wf,
            "agent_run_run_id": "child-run-A",
            "source_workflow_id": "mm:wf-1",
            "source_run_id": "run-99",
            "step_execution_id": "mm:wf-1:run-99:step:execution:1",
            "source_generation": child_wf,
            "projection_revision": 1,
            "state": "running",
            "reason_code": "running",
            "wait_code": "none",
        }
        fields.update(overrides)
        return build_progress_projection(**fields).canonical_dict()

    def _get_steps_response(ledger: dict[str, Any]) -> dict[str, Any]:
        app = FastAPI()
        app.include_router(router)
        mock_service = AsyncMock()
        mock_service.describe_execution.return_value = (
            _build_execution_record()
        )
        app.dependency_overrides[_get_service] = lambda: mock_service
        _override_query_client(app, ledger=ledger)
        _override_user_dependencies(app, is_superuser=True)
        with TestClient(app) as test_client:
            response = test_client.get("/api/executions/mm:wf-1/steps")
        assert response.status_code == 200
        return response.json()

    parent.agent_run_progress(_payload(projection_revision=1))
    ledger = parent.get_step_ledger()
    assert ledger["steps"][0]["summary"] == "Agent is running."
    progress = parent.get_progress()
    assert progress["awaitingExternal"] == 1
    assert progress["total"] == 1
    body = _get_steps_response(ledger)
    assert body["steps"][0]["summary"] == "Agent is running."
    assert body["steps"][0]["waitingReason"] is None

    parent.agent_run_progress(
        _payload(
            projection_revision=2,
            state="awaiting_feedback",
            reason_code="awaiting_feedback",
            wait_code="feedback",
        )
    )
    ledger = parent.get_step_ledger()
    assert ledger["steps"][0]["waitingReason"] == "feedback"
    body = _get_steps_response(ledger)
    assert body["steps"][0]["waitingReason"] == "feedback"
    assert body["steps"][0]["summary"] == "Waiting for feedback."


def test_get_execution_steps_enriches_missing_agent_run_ids_once() -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    mock_service.describe_execution.return_value = _build_execution_record()
    app.dependency_overrides[_get_service] = lambda: mock_service

    def _ledger_step(
        *,
        logical_step_id: str,
        order: int,
        tool_type: str,
        child_workflow_id: str,
    ) -> dict[str, object]:
        return {
            "logicalStepId": logical_step_id,
            "order": order,
            "title": logical_step_id,
            "tool": {
                "type": tool_type,
                "name": (
                    "codex_cli"
                    if tool_type == "agent_runtime"
                    else "repo.run_tests"
                ),
            },
            "dependsOn": [],
            "status": "awaiting_external",
            "waitingReason": "Awaiting child workflow progress",
            "attentionRequired": False,
            "attempt": 1,
            "startedAt": "2026-04-08T12:00:00Z",
            "updatedAt": "2026-04-08T12:01:00Z",
            "summary": "Awaiting child workflow",
            "checks": [],
            "refs": {
                "childWorkflowId": child_workflow_id,
                "childRunId": None,
                "agentRunId": None,
            },
            "artifacts": {
                "outputSummary": None,
                "outputPrimary": None,
                "runtimeStdout": None,
                "runtimeStderr": None,
                "runtimeMergedLogs": None,
                "runtimeDiagnostics": None,
                "providerSnapshot": None,
            },
            "lastError": None,
        }

    _override_query_client(
        app,
        ledger={
            "workflowId": "mm:wf-1",
            "runId": "run-99",
            "runScope": "latest",
            "steps": [
                _ledger_step(
                    logical_step_id="delegate-agent",
                    order=1,
                    tool_type="agent_runtime",
                    child_workflow_id="mm:wf-1:agent:delegate-agent",
                ),
                _ledger_step(
                    logical_step_id="second-agent",
                    order=2,
                    tool_type="agent_runtime",
                    child_workflow_id="mm:wf-1:agent:second-agent",
                ),
                _ledger_step(
                    logical_step_id="run-tests",
                    order=3,
                    tool_type="skill",
                    child_workflow_id="mm:wf-1:tool:run-tests",
                ),
            ],
        },
    )
    _override_user_dependencies(app, is_superuser=True)
    to_thread_calls: list[tuple[object, tuple[object, ...], dict[str, object]]] = []

    async def _fake_to_thread(
        func: object, /, *args: object, **kwargs: object
    ) -> dict[str, str]:
        to_thread_calls.append((func, args, kwargs))
        return {
            "mm:wf-1:agent:delegate-agent": "agent-run-1",
            "mm:wf-1:agent:second-agent": "agent-run-2",
        }

    with patch(
        "api_service.api.routers.executions.asyncio.to_thread",
        new=_fake_to_thread,
    ):
        with TestClient(app) as test_client:
            response = test_client.get("/api/executions/mm:wf-1/steps")

    assert response.status_code == 200
    payload = response.json()
    assert "task" + "RunId" not in payload["steps"][0]["refs"]
    assert "task" + "RunId" not in payload["steps"][1]["refs"]
    assert "task" + "RunId" not in payload["steps"][2]["refs"]
    assert payload["steps"][0]["refs"]["agentRunId"] == "agent-run-1"
    assert payload["steps"][1]["refs"]["agentRunId"] == "agent-run-2"
    assert len(to_thread_calls) == 1
    assert to_thread_calls[0][1] == (
        (
            "mm:wf-1:agent:delegate-agent",
            "mm:wf-1:agent:second-agent",
        ),
    )


def _step_execution_manifest_payload(
    *,
    artifact_ref: str,
    attempt: int,
    status: str = "completed",
) -> dict[str, object]:
    return {
        "schemaVersion": "v1",
        "stepExecutionId": f"mm:wf-1:run-99:implement:execution:{attempt}",
        "workflowId": "mm:wf-1",
        "runId": "run-99",
        "logicalStepId": "implement",
        "executionOrdinal": attempt,
        "executionScope": "run",
        "reason": "runtime_recovered" if attempt > 1 else "initial_execution",
        "status": status,
        "terminalDisposition": "accepted" if status == "completed" else "retryable",
        "startedAt": "2026-05-19T10:00:00Z",
        "updatedAt": "2026-05-19T10:01:00Z",
        "input": {"preparedInputRef": f"art-input-{attempt}"},
        "context": {
            "contextBundleRef": f"art-context-{attempt}",
            "retrievalManifestRef": f"artifact://retrieval-manifests/{attempt}",
            "memoryManifestRef": f"attempt-memory-manifest://sha256:{attempt}",
        },
        "workspace": {
            "workspacePolicy": "continue_from_previous_execution",
            "baselineRef": f"art-workspace-{attempt}",
            "gitDisposition": "candidate",
        },
        "execution": {
            "childWorkflowId": f"child-{attempt}",
            "childRunId": f"child-run-{attempt}",
            "agentRunId": f"agent-run-{attempt}",
        },
        "outputs": {
            "summary": f"Attempt {attempt} summary",
            "outputSummaryRef": f"art-summary-{attempt}",
            "outputPrimaryRef": f"art-output-{attempt}",
        },
        "checks": [
            {
                "kind": "quality_gate",
                "status": "passed" if status == "completed" else "failed",
                "artifactRef": f"art-check-{attempt}",
            }
        ],
        "sideEffects": {
            "gitDisposition": "candidate",
            "publicationRef": f"art-publish-{attempt}",
        },
        "dependencyEffects": {"invalidatedStepRefs": [artifact_ref]},
        "budget": {"budgetRef": f"art-budget-{attempt}"},
    }


def test_get_execution_step_executions_returns_bounded_manifest_history() -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    mock_service.describe_execution.return_value = _build_execution_record()
    app.dependency_overrides[_get_service] = lambda: mock_service
    _override_query_client(
        app,
        ledger={
            "workflowId": "mm:wf-1",
            "runId": "run-99",
            "runScope": "latest",
            "steps": [
                {
                    "logicalStepId": "implement",
                    "order": 1,
                    "title": "Implement",
                    "tool": {"type": "skill", "name": "jira-implement"},
                    "dependsOn": [],
                    "status": "completed",
                    "waitingReason": None,
                    "attentionRequired": False,
                    "attempt": 2,
                    "startedAt": "2026-05-19T10:00:00Z",
                    "updatedAt": "2026-05-19T10:01:00Z",
                    "summary": "Done",
                    "checks": [],
                    "refs": {
                        "childWorkflowId": None,
                        "childRunId": None,
                        "agentRunId": None,
                        "latestStepExecutionManifestRef": "art-attempt-2",
                        "stepExecutionManifestRefs": ["art-attempt-1", "art-attempt-2"],
                    },
                    "artifacts": {},
                    "lastError": None,
                }
            ],
        },
    )
    app.dependency_overrides[get_instance_access] = lambda: OperatorAdmission(
        via="loopback"
    )

    app.dependency_overrides[executions_module.get_artifact_access] = (
        lambda: access_for_test("operator")
    )

    async def _read_artifact(**kwargs):
        artifact_id = kwargs["artifact_id"]
        payload = _step_execution_manifest_payload(
            artifact_ref=artifact_id,
            attempt=1 if artifact_id == "art-attempt-1" else 2,
        )
        return SimpleNamespace(artifact_id=artifact_id), json.dumps(payload).encode()

    artifact_service = SimpleNamespace(read=AsyncMock(side_effect=_read_artifact))
    app.dependency_overrides[get_async_session] = _empty_session_override

    with patch(
        "api_service.api.routers.executions.get_temporal_artifact_service",
        return_value=artifact_service,
    ):
        with TestClient(app) as test_client:
            response = test_client.get(
                "/api/executions/mm:wf-1/steps/implement/step-executions"
            )

    assert response.status_code == 200
    payload = response.json()
    assert payload["workflowId"] == "mm:wf-1"
    assert payload["runId"] == "run-99"
    assert payload["logicalStepId"] == "implement"
    assert [item["executionOrdinal"] for item in payload["stepExecutions"]] == [1, 2]
    assert payload["stepExecutions"][1]["manifestRefs"] == {
        "manifestArtifactRef": "art-attempt-2"
    }
    assert payload["stepExecutions"][1]["runtimeChildRefs"] == {
        "childWorkflowId": "child-2",
        "childRunId": "child-run-2",
        "agentRunId": "agent-run-2",
    }
    assert payload["stepExecutions"][1]["workspacePolicy"] == (
        "continue_from_previous_execution"
    )
    assert payload["stepExecutions"][1]["gitDisposition"] == "candidate"
    assert payload["stepExecutions"][1]["qualityGateVerdict"] == "passed"
    assert payload["stepExecutions"][1]["timing"] == {
        "startedAt": "2026-05-19T10:00:00Z",
        "endedAt": "2026-05-19T10:01:00Z",
        "durationMs": 60000,
        "elapsedMs": 60000,
        "serverNow": "2026-05-19T10:01:00Z",
        "precision": "fallback",
        "preserved": False,
    }
    assert "summary" not in payload["stepExecutions"][1]["outputRefs"]
    assert artifact_service.read.await_args_list[0] == call(
        artifact_id="art-attempt-1",
        access=access_for_test("operator"),
    )


def test_get_execution_step_executions_sanitizes_failed_attempt_summary() -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    mock_service.describe_execution.return_value = _build_execution_record()
    app.dependency_overrides[_get_service] = lambda: mock_service
    _override_query_client(
        app,
        ledger={
            "workflowId": "mm:wf-1",
            "runId": "run-99",
            "runScope": "latest",
            "steps": [
                {
                    "logicalStepId": "implement",
                    "order": 1,
                    "title": "Implement",
                    "tool": {"type": "skill", "name": "jira-implement"},
                    "dependsOn": [],
                    "status": "failed",
                    "waitingReason": None,
                    "attentionRequired": True,
                    "attempt": 1,
                    "startedAt": "2026-05-19T10:00:00Z",
                    "updatedAt": "2026-05-19T10:01:00Z",
                    "summary": "Failed",
                    "checks": [],
                    "refs": {
                        "childWorkflowId": None,
                        "childRunId": None,
                        "agentRunId": None,
                        "latestStepExecutionManifestRef": "art-attempt-1",
                        "stepExecutionManifestRefs": ["art-attempt-1"],
                    },
                    "artifacts": {},
                    "lastError": None,
                }
            ],
        },
    )
    _override_user_dependencies(app, is_superuser=True)
    raw_token = "ghp_123456789012345678901234567890123456"
    payload = _step_execution_manifest_payload(
        artifact_ref="art-attempt-1",
        attempt=1,
        status="failed",
    )
    payload["outputs"] = {
        "summary": f"failed with token={raw_token}",
        "diagnosticsRef": "art-diagnostics-1",
    }
    artifact_service = SimpleNamespace(
        read=AsyncMock(
            return_value=(
                SimpleNamespace(artifact_id="art-attempt-1"),
                json.dumps(payload).encode(),
            )
        )
    )
    app.dependency_overrides[get_async_session] = _empty_session_override

    with patch(
        "api_service.api.routers.executions.get_temporal_artifact_service",
        return_value=artifact_service,
    ):
        with TestClient(app) as test_client:
            response = test_client.get(
                "/api/executions/mm:wf-1/steps/implement/step-executions"
            )

    assert response.status_code == 200
    dumped = response.text
    assert raw_token not in dumped
    assert "token=[REDACTED]" in dumped
    assert response.json()["stepExecutions"][0]["outputRefs"] == {
        "diagnosticsRef": "art-diagnostics-1"
    }


def test_get_execution_step_execution_returns_bounded_detail_refs() -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    mock_service.describe_execution.return_value = _build_execution_record()
    app.dependency_overrides[_get_service] = lambda: mock_service
    _override_query_client(
        app,
        ledger={
            "workflowId": "mm:wf-1",
            "runId": "run-99",
            "runScope": "latest",
            "steps": [
                {
                    "logicalStepId": "implement",
                    "order": 1,
                    "title": "Implement",
                    "tool": {"type": "skill", "name": "jira-implement"},
                    "dependsOn": [],
                    "status": "completed",
                    "waitingReason": None,
                    "attentionRequired": False,
                    "attempt": 2,
                    "startedAt": "2026-05-19T10:00:00Z",
                    "updatedAt": "2026-05-19T10:01:00Z",
                    "summary": "Done",
                    "checks": [],
                    "refs": {
                        "childWorkflowId": None,
                        "childRunId": None,
                        "agentRunId": None,
                        "latestStepExecutionManifestRef": "art-attempt-2",
                        "stepExecutionManifestRefs": ["art-attempt-1", "art-attempt-2"],
                    },
                    "artifacts": {},
                    "lastError": None,
                }
            ],
        },
    )
    app.dependency_overrides[get_instance_access] = lambda: OperatorAdmission(
        via="loopback"
    )
    app.dependency_overrides[executions_module.get_artifact_access] = (
        lambda: access_for_test("operator")
    )
    payload = _step_execution_manifest_payload(
        artifact_ref="art-attempt-2",
        attempt=2,
    )
    artifact_service = SimpleNamespace(
        read=AsyncMock(
            side_effect=[
                (
                    SimpleNamespace(artifact_id="art-attempt-1"),
                    json.dumps(
                        _step_execution_manifest_payload(
                            artifact_ref="art-attempt-1",
                            attempt=1,
                        )
                    ).encode(),
                ),
                (
                    SimpleNamespace(artifact_id="art-attempt-2"),
                    json.dumps(payload).encode(),
                ),
            ]
        )
    )
    app.dependency_overrides[get_async_session] = _empty_session_override

    with patch(
        "api_service.api.routers.executions.get_temporal_artifact_service",
        return_value=artifact_service,
    ):
        with TestClient(app) as test_client:
            response = test_client.get(
                "/api/executions/mm:wf-1/steps/implement/step-executions/2"
            )

    assert response.status_code == 200
    body = response.json()
    assert body["executionOrdinal"] == 2
    assert "lineage" not in body
    assert "sourceExecutionOrdinal" not in body
    assert body["inputRefs"] == {"preparedInputRef": "art-input-2"}
    assert body["contextRefs"] == {
        "contextBundleRef": "art-context-2",
        "retrievalManifestRef": "artifact://retrieval-manifests/2",
        "memoryManifestRef": "attempt-memory-manifest://sha256:2",
    }
    assert "retrievalContent" not in body["contextRefs"]
    assert "providerPayload" not in response.text
    assert body["workspaceRefs"] == {
        "baselineRef": "art-workspace-2",
    }
    assert body["executionRefs"] == {
        "childWorkflowId": "child-2",
        "childRunId": "child-run-2",
        "agentRunId": "agent-run-2",
    }
    assert body["checkRefs"] == [{"artifactRef": "art-check-2"}]
    assert body["sideEffectRefs"] == {"publicationRef": "art-publish-2"}
    assert body["dependencyEffectRefs"] == {
        "invalidatedStepRefs": ["art-attempt-2"]
    }
    assert "outputs" not in body
    assert all(
        item.kwargs["access"].principal == instance_operator_principal()
        and item.kwargs["access"].is_operator
        for item in artifact_service.read.await_args_list
    )


def test_get_execution_step_executions_degraded_older_ref_uses_per_ref_ordinal() -> None:
    """A degraded older ref must keep its per-ref ordinal, not the row-level
    latest attempt count, so it cannot shadow the valid latest attempt or
    produce duplicate ordinals (PR #2530 review P2)."""
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    mock_service.describe_execution.return_value = _build_execution_record()
    app.dependency_overrides[_get_service] = lambda: mock_service
    _override_query_client(
        app,
        ledger={
            "workflowId": "mm:wf-1",
            "runId": "run-99",
            "runScope": "latest",
            "steps": [
                {
                    "logicalStepId": "implement",
                    "order": 1,
                    "title": "Implement",
                    "tool": {"type": "skill", "name": "jira-implement"},
                    "dependsOn": [],
                    "status": "completed",
                    "waitingReason": None,
                    "attentionRequired": False,
                    # Row-level latest attempt count is 2; the older ref is
                    # degraded. The buggy path mapped it onto ordinal 2.
                    "attempt": 2,
                    "startedAt": "2026-05-19T10:00:00Z",
                    "updatedAt": "2026-05-19T10:01:00Z",
                    "summary": "Done",
                    "checks": [],
                    "refs": {
                        "childWorkflowId": None,
                        "childRunId": None,
                        "agentRunId": None,
                        "latestStepExecutionManifestRef": "art-attempt-2",
                        "stepExecutionManifestRefs": ["art-attempt-1", "art-attempt-2"],
                    },
                    "artifacts": {},
                    "lastError": None,
                }
            ],
        },
    )
    _override_user_dependencies(app, is_superuser=True)

    async def _read_artifact(**kwargs):
        artifact_id = kwargs["artifact_id"]
        if artifact_id == "art-attempt-1":
            # Malformed body -> degraded projection.
            return SimpleNamespace(artifact_id=artifact_id), b"{not-json"
        payload = _step_execution_manifest_payload(
            artifact_ref=artifact_id,
            attempt=2,
        )
        return SimpleNamespace(artifact_id=artifact_id), json.dumps(payload).encode()

    artifact_service = SimpleNamespace(read=AsyncMock(side_effect=_read_artifact))
    app.dependency_overrides[get_async_session] = _empty_session_override

    with patch(
        "api_service.api.routers.executions.get_temporal_artifact_service",
        return_value=artifact_service,
    ):
        with TestClient(app) as test_client:
            list_response = test_client.get(
                "/api/executions/mm:wf-1/steps/implement/step-executions"
            )
            detail_latest = test_client.get(
                "/api/executions/mm:wf-1/steps/implement/step-executions/2"
            )
            detail_degraded = test_client.get(
                "/api/executions/mm:wf-1/steps/implement/step-executions/1"
            )

    assert list_response.status_code == 200
    items = list_response.json()["stepExecutions"]
    ordinals = [item["executionOrdinal"] for item in items]
    # No duplicate ordinals: degraded older ref keeps ordinal 1.
    assert ordinals == [1, 2]
    degraded_item = items[0]
    assert degraded_item["manifestArtifactRef"] == "art-attempt-1"
    assert degraded_item["executionOrdinal"] == 1
    assert degraded_item["stepExecutionId"].endswith(":execution:1:invalid")
    assert (
        degraded_item["compatibilityDecision"]["failureCode"]
        == "malformed_step_execution_manifest"
    )
    valid_item = items[1]
    assert valid_item["manifestArtifactRef"] == "art-attempt-2"
    assert valid_item["executionOrdinal"] == 2
    assert valid_item.get("compatibilityDecision") is None
    assert valid_item["status"] == "completed"

    # The valid latest attempt must win at ordinal 2, not the degraded ref.
    assert detail_latest.status_code == 200
    latest_body = detail_latest.json()
    assert latest_body["executionOrdinal"] == 2
    assert latest_body["status"] == "completed"
    assert latest_body.get("compatibilityDecision") is None

    # The degraded older ref is addressable at its own ordinal 1.
    assert detail_degraded.status_code == 200
    degraded_body = detail_degraded.json()
    assert degraded_body["executionOrdinal"] == 1
    assert (
        degraded_body["compatibilityDecision"]["failureCode"]
        == "malformed_step_execution_manifest"
    )


def test_get_execution_step_executions_preserves_artifact_authorization() -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    mock_service.describe_execution.return_value = _build_execution_record()
    app.dependency_overrides[_get_service] = lambda: mock_service
    _override_query_client(
        app,
        ledger={
            "workflowId": "mm:wf-1",
            "runId": "run-99",
            "runScope": "latest",
            "steps": [
                {
                    "logicalStepId": "implement",
                    "order": 1,
                    "title": "Implement",
                    "tool": {},
                    "dependsOn": [],
                    "status": "failed",
                    "waitingReason": None,
                    "attentionRequired": False,
                    "attempt": 1,
                    "startedAt": "2026-05-19T10:00:00Z",
                    "updatedAt": "2026-05-19T10:01:00Z",
                    "summary": None,
                    "checks": [],
                    "refs": {
                        "childWorkflowId": None,
                        "childRunId": None,
                        "agentRunId": None,
                        "latestStepExecutionManifestRef": "art-attempt-1",
                        "stepExecutionManifestRefs": ["art-attempt-1"],
                    },
                    "artifacts": {},
                    "lastError": None,
                }
            ],
        },
    )
    _override_user_dependencies(app, is_superuser=True)
    artifact_service = SimpleNamespace(
        read=AsyncMock(side_effect=TemporalArtifactAuthorizationError())
    )
    app.dependency_overrides[get_async_session] = _empty_session_override

    with patch(
        "api_service.api.routers.executions.get_temporal_artifact_service",
        return_value=artifact_service,
    ):
        with TestClient(app) as test_client:
            response = test_client.get(
                "/api/executions/mm:wf-1/steps/implement/step-executions"
            )

    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "step_execution_manifest_unauthorized"

def test_get_execution_steps_returns_503_for_temporal_rpc_errors() -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    mock_service.describe_execution.return_value = _build_execution_record()
    app.dependency_overrides[_get_service] = lambda: mock_service
    _override_query_client(
        app,
        error=RPCError("Connection failed", RPCStatusCode.UNAVAILABLE, None),
    )
    _override_user_dependencies(app, is_superuser=True)

    with TestClient(app) as test_client:
        response = test_client.get("/api/executions/mm:wf-1/steps")

    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "temporal_unavailable"

def test_get_execution_steps_returns_503_for_slow_temporal_query(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    mock_service.describe_execution.return_value = _build_execution_record()
    app.dependency_overrides[_get_service] = lambda: mock_service
    _override_query_client(
        app,
        ledger={"workflowId": "mm:wf-1", "runId": "run-99", "steps": []},
        delay_seconds=0.2,
    )
    _override_user_dependencies(app, is_superuser=True)
    monkeypatch.setattr(
        settings.temporal_dashboard,
        "live_query_timeout_seconds",
        0.01,
    )
    observed_timeouts: list[float] = []

    async def fail_fast_timeout(awaitable, *, timeout: float):
        observed_timeouts.append(timeout)
        awaitable.close()
        raise TimeoutError

    with (
        patch(
            "api_service.api.routers.executions.asyncio.wait_for",
            side_effect=fail_fast_timeout,
        ),
        TestClient(app) as test_client,
    ):
        response = test_client.get("/api/executions/mm:wf-1/steps")

    assert response.status_code == 503
    assert observed_timeouts == [0.01]
    assert response.json()["detail"]["code"] == "temporal_unavailable"

def test_get_execution_steps_uses_projection_fallback_when_temporal_query_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    user = _override_user_dependencies(app, is_superuser=False)
    record = _build_execution_record(owner_id=str(user.id))
    record.memo = {
        **record.memo,
        "summary": "Executing plan step 1/1: implement",
    }
    record.parameters = {
        "workflow": {
            "steps": [
                {
                    "id": "implement",
                    "title": "Implement fix",
                    "type": "skill",
                    "skill": {"id": "pr-resolver"},
                },
            ],
        },
    }
    mock_service.describe_execution.return_value = record
    app.dependency_overrides[_get_service] = lambda: mock_service
    session = AsyncMock()
    app.dependency_overrides[get_async_session] = lambda: session
    _override_query_client(
        app,
        error=RPCError(
            "Unable to query workflow due to Workflow Task in failed state.",
            RPCStatusCode.FAILED_PRECONDITION,
            None,
        ),
    )
    async def _raise_sync_failure(*_args, **_kwargs):
        raise RPCError("Temporal query failed", RPCStatusCode.FAILED_PRECONDITION, None)

    monkeypatch.setattr(
        "api_service.core.sync.fetch_and_sync_execution",
        _raise_sync_failure,
    )

    with TestClient(app) as test_client:
        response = test_client.get("/api/executions/mm:wf-1/steps")

    assert response.status_code == 200
    payload = response.json()
    assert payload["workflowId"] == "mm:wf-1"
    assert payload["steps"][0]["logicalStepId"] == "implement"
    assert payload["steps"][0]["status"] == "executing"
    session.rollback.assert_awaited_once()
    assert mock_service.describe_execution.await_args.kwargs["include_orphaned"] is True

def test_get_execution_steps_falls_back_to_stored_task_steps_when_temporal_query_times_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    record = _build_execution_record()
    record.memo = {
        **record.memo,
        "summary": "Executing plan step 2/2: moonspec-implement",
    }
    record.parameters = {
        "workflow": {
            "steps": [
                {
                    "id": "fetch-issue",
                    "title": "Fetch issue",
                    "type": "tool",
                    "tool": {"id": "jira.get_issue"},
                },
                {
                    "id": "implement",
                    "title": "Implement issue",
                    "type": "skill",
                    "skill": {"id": "moonspec-implement"},
                    "dependsOn": ["fetch-issue"],
                },
            ],
        },
    }
    mock_service.describe_execution.return_value = record
    app.dependency_overrides[_get_service] = lambda: mock_service
    _override_query_client(
        app,
        ledger={"workflowId": "mm:wf-1", "runId": "run-99", "steps": []},
        delay_seconds=0.2,
    )
    _override_user_dependencies(app, is_superuser=True)
    monkeypatch.setattr(
        settings.temporal_dashboard,
        "live_query_timeout_seconds",
        0.01,
    )

    with TestClient(app) as test_client:
        response = test_client.get("/api/executions/mm:wf-1/steps")

    assert response.status_code == 200
    payload = response.json()
    assert payload["workflowId"] == "mm:wf-1"
    assert payload["runId"] == "run-2"
    assert [step["logicalStepId"] for step in payload["steps"]] == [
        "fetch-issue",
        "implement",
    ]
    assert payload["steps"][0]["tool"] == {
        "type": "tool",
        "name": "jira.get_issue",
    }
    assert payload["steps"][1]["tool"]["name"] == "moonspec-implement"
    assert payload["steps"][1]["dependsOn"] == ["fetch-issue"]
    assert payload["steps"][1]["status"] == "executing"
    assert payload["steps"][1]["executionOrdinal"] == 1

def test_get_execution_steps_fallback_prefers_structured_step_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    record = _build_execution_record()
    record.memo = {
        **record.memo,
        "summary": "Executing plan step 1/2: fetch-issue",
        "mm_current_step_order": 2,
    }
    record.parameters = {
        "workflow": {
            "steps": [
                {
                    "id": "fetch-issue",
                    "title": "Fetch issue",
                    "type": "tool",
                    "tool": {"id": "jira.get_issue"},
                },
                {
                    "id": "implement",
                    "title": "Implement issue",
                    "type": "skill",
                    "skill": {"id": "moonspec-implement"},
                    "dependsOn": ["fetch-issue"],
                },
            ],
        },
    }
    mock_service.describe_execution.return_value = record
    app.dependency_overrides[_get_service] = lambda: mock_service
    _override_query_client(
        app,
        ledger={"workflowId": "mm:wf-1", "runId": "run-99", "steps": []},
        delay_seconds=0.2,
    )
    _override_user_dependencies(app, is_superuser=True)
    monkeypatch.setattr(
        settings.temporal_dashboard,
        "live_query_timeout_seconds",
        0.01,
    )

    with TestClient(app) as test_client:
        response = test_client.get("/api/executions/mm:wf-1/steps")

    assert response.status_code == 200
    payload = response.json()
    # The structured memo field wins over the stale summary string.
    assert payload["steps"][1]["status"] == "executing"
    assert payload["steps"][0]["status"] == "ready"

def test_get_execution_steps_fallback_preserves_independent_steps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    record = _build_execution_record()
    record.memo = {
        **record.memo,
        "summary": "Executing plan step 1/3: alpha",
    }
    record.parameters = {
        "workflow": {
            "steps": [
                {
                    "id": "alpha",
                    "title": "Alpha",
                    "type": "tool",
                    "tool": {"id": "tool.alpha"},
                },
                {
                    "id": "beta",
                    "title": "Beta",
                    "type": "tool",
                    "tool": {"id": "tool.beta"},
                },
                {
                    "id": "gamma",
                    "title": "Gamma",
                    "type": "tool",
                    "tool": {"id": "tool.gamma"},
                },
            ],
        },
    }
    mock_service.describe_execution.return_value = record
    app.dependency_overrides[_get_service] = lambda: mock_service
    _override_query_client(
        app,
        ledger={"workflowId": "mm:wf-1", "runId": "run-99", "steps": []},
        delay_seconds=0.2,
    )
    _override_user_dependencies(app, is_superuser=True)
    monkeypatch.setattr(
        settings.temporal_dashboard,
        "live_query_timeout_seconds",
        0.01,
    )

    with TestClient(app) as test_client:
        response = test_client.get("/api/executions/mm:wf-1/steps")

    assert response.status_code == 200
    payload = response.json()
    # No step declared ``dependsOn`` so the fallback must not fabricate a chain
    # — independent steps should remain runnable in parallel.
    assert payload["steps"][0]["dependsOn"] == []
    assert payload["steps"][1]["dependsOn"] == []
    assert payload["steps"][2]["dependsOn"] == []
    assert payload["steps"][0]["status"] == "executing"
    assert payload["steps"][1]["status"] == "ready"
    assert payload["steps"][2]["status"] == "ready"


def test_get_execution_steps_uses_terminal_step_ledger_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    record = _build_execution_record(state=MoonMindWorkflowState.FAILED)
    record.close_status = TemporalExecutionCloseStatus.FAILED
    mock_service.describe_execution.return_value = record
    app.dependency_overrides[_get_service] = lambda: mock_service
    _override_query_client(
        app,
        ledger={"workflowId": "mm:wf-1", "runId": "run-99", "steps": []},
    )
    _override_user_dependencies(app, is_superuser=True)
    monkeypatch.setattr(
        settings.temporal_dashboard,
        "live_query_timeout_seconds",
        0.01,
    )
    monkeypatch.setattr(
        settings.temporal_dashboard,
        "terminal_step_ledger_query_timeout_seconds",
        12.0,
    )
    observed_timeouts: list[float] = []

    async def passthrough_timeout(
        awaitable,
        timeout: float | None = None,
        *_args,
        **_kwargs,
    ):
        if timeout is not None:
            observed_timeouts.append(timeout)
        return await awaitable

    with (
        patch(
            "api_service.api.routers.executions.asyncio.wait_for",
            side_effect=passthrough_timeout,
        ),
        TestClient(app) as test_client,
    ):
        response = test_client.get("/api/executions/mm:wf-1/steps")

    assert response.status_code == 200
    assert observed_timeouts == [12.0]


def test_get_execution_steps_does_not_use_projection_fallback_for_terminal_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    record = _build_execution_record(state=MoonMindWorkflowState.FAILED)
    record.close_status = TemporalExecutionCloseStatus.FAILED
    record.memo = {
        **record.memo,
        "summary": "Executing plan step 2/3: verify",
        "mm_current_step_order": 2,
    }
    record.parameters = {
        "workflow": {
            "steps": [
                {
                    "id": "plan",
                    "title": "Plan",
                    "type": "skill",
                    "skill": {"id": "plan"},
                },
                {
                    "id": "verify",
                    "title": "Verify",
                    "type": "skill",
                    "skill": {"id": "verify"},
                },
                {
                    "id": "publish",
                    "title": "Publish",
                    "type": "skill",
                    "skill": {"id": "publish"},
                },
            ],
        },
    }
    mock_service.describe_execution.return_value = record
    app.dependency_overrides[_get_service] = lambda: mock_service
    _override_query_client(
        app,
        error=RPCError("Connection failed", RPCStatusCode.UNAVAILABLE, None),
    )
    _override_user_dependencies(app, is_superuser=True)
    monkeypatch.setattr(
        settings.temporal_dashboard,
        "terminal_step_ledger_query_timeout_seconds",
        12.0,
    )

    with TestClient(app) as test_client:
        response = test_client.get("/api/executions/mm:wf-1/steps")

    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "temporal_unavailable"


def test_get_execution_steps_returns_500_for_invalid_ledger_payload() -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    mock_service.describe_execution.return_value = _build_execution_record()
    app.dependency_overrides[_get_service] = lambda: mock_service
    _override_query_client(app, ledger={})
    _override_user_dependencies(app, is_superuser=True)

    with TestClient(app) as test_client:
        response = test_client.get("/api/executions/mm:wf-1/steps")

    assert response.status_code == 500
    assert response.json()["detail"]["code"] == "invalid_execution_query_payload"

def test_get_execution_steps_rejects_unsupported_workflow_types() -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    mock_service.describe_execution.return_value = _build_execution_record(
        workflow_type=TemporalWorkflowType.MANIFEST_INGEST
    )
    app.dependency_overrides[_get_service] = lambda: mock_service
    _override_query_client(app, ledger={})
    _override_user_dependencies(app, is_superuser=True)

    with TestClient(app) as test_client:
        response = test_client.get("/api/executions/mm:wf-1/steps")

    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "invalid_execution_query"

def test_describe_execution_includes_report_projection_when_latest_report_artifacts_exist() -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    record = _build_execution_record()
    mock_service.describe_execution.return_value = record
    app.dependency_overrides[_get_service] = lambda: mock_service
    app.dependency_overrides[get_async_session] = lambda: SimpleNamespace(
        get=AsyncMock(return_value=None),
        rollback=AsyncMock(),
    )
    _override_temporal_client(app)
    _override_user_dependencies(app, is_superuser=True)

    primary_artifact = SimpleNamespace(
        artifact_id='art-primary',
        status=TemporalArtifactStatus.COMPLETE,
        sha256='sha-primary',
        size_bytes=128,
        content_type='text/markdown',
        encryption=TemporalArtifactEncryption.NONE,
        metadata_json={
            'report_type': 'security_pentest_report',
            'report_scope': 'final',
            'finding_counts': {'total': 3},
            'severity_counts': {'high': 1},
        },
    )
    summary_artifact = SimpleNamespace(
        artifact_id='art-summary',
        status=TemporalArtifactStatus.COMPLETE,
        sha256='sha-summary',
        size_bytes=64,
        content_type='application/json',
        encryption=TemporalArtifactEncryption.NONE,
        metadata_json={
            'report_type': 'security_pentest_report',
            'report_scope': 'final',
        },
    )
    structured_artifact = SimpleNamespace(
        artifact_id='art-structured',
        status=TemporalArtifactStatus.COMPLETE,
        sha256='sha-structured',
        size_bytes=96,
        content_type='application/json',
        encryption=TemporalArtifactEncryption.NONE,
        metadata_json={
            'report_type': 'security_pentest_report',
            'report_scope': 'final',
        },
    )
    evidence_artifact = SimpleNamespace(
        artifact_id='art-evidence',
        status=TemporalArtifactStatus.COMPLETE,
        sha256='sha-evidence',
        size_bytes=256,
        content_type='application/zstd',
        encryption=TemporalArtifactEncryption.NONE,
        metadata_json={
            'report_type': 'security_pentest_report',
            'report_scope': 'final',
        },
    )
    artifact_service = SimpleNamespace(
        list_for_execution=AsyncMock(
            side_effect=[
                [primary_artifact],
                [summary_artifact],
                [structured_artifact],
                [evidence_artifact],
            ]
        )
    )

    with patch(
        'api_service.api.routers.executions.get_temporal_artifact_service',
        return_value=artifact_service,
    ):
        with TestClient(app) as test_client:
            response = test_client.get('/api/executions/mm:wf-1')

    assert response.status_code == 200
    payload = response.json()
    assert artifact_service.list_for_execution.await_args_list == [
        call(
            namespace='moonmind',
            workflow_id='mm:wf-1',
            run_id='run-2',
            access=access_for_test("operator"),
            link_type='report.primary',
            latest_only=True,
        ),
        call(
            namespace='moonmind',
            workflow_id='mm:wf-1',
            run_id='run-2',
            access=access_for_test("operator"),
            link_type='report.summary',
            latest_only=True,
        ),
        call(
            namespace='moonmind',
            workflow_id='mm:wf-1',
            run_id='run-2',
            access=access_for_test("operator"),
            link_type='report.structured',
            latest_only=True,
        ),
        call(
            namespace='moonmind',
            workflow_id='mm:wf-1',
            run_id='run-2',
            access=access_for_test("operator"),
            link_type='report.evidence',
            latest_only=True,
        ),
    ]
    assert payload['reportProjection'] == {
        'hasReport': True,
        'latestReportRef': {
            'artifact_ref_v': 1,
            'artifact_id': 'art-primary',
        },
        'latestReportSummaryRef': {
            'artifact_ref_v': 1,
            'artifact_id': 'art-summary',
        },
        'reportArtifactRefs': {
            'report.primary': {
                'artifact_ref_v': 1,
                'artifact_id': 'art-primary',
            },
            'report.summary': {
                'artifact_ref_v': 1,
                'artifact_id': 'art-summary',
            },
            'report.structured': {
                'artifact_ref_v': 1,
                'artifact_id': 'art-structured',
            },
            'report.evidence': {
                'artifact_ref_v': 1,
                'artifact_id': 'art-evidence',
            },
        },
        'reportType': 'security_pentest_report',
        'reportStatus': 'final',
        'findingCounts': {'total': 3},
        'severityCounts': {'high': 1},
    }

def test_describe_execution_report_projection_degrades_safely_when_no_report_exists() -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    record = _build_execution_record()
    mock_service.describe_execution.return_value = record
    app.dependency_overrides[_get_service] = lambda: mock_service
    app.dependency_overrides[get_async_session] = lambda: SimpleNamespace(
        get=AsyncMock(return_value=None),
        rollback=AsyncMock(),
    )
    _override_temporal_client(app)
    _override_user_dependencies(app, is_superuser=True)

    artifact_service = SimpleNamespace(list_for_execution=AsyncMock(return_value=[]))

    with patch(
        'api_service.api.routers.executions.get_temporal_artifact_service',
        return_value=artifact_service,
    ):
        with TestClient(app) as test_client:
            response = test_client.get('/api/executions/mm:wf-1')

    assert response.status_code == 200
    payload = response.json()
    assert artifact_service.list_for_execution.await_args_list == [
        call(
            namespace='moonmind',
            workflow_id='mm:wf-1',
            run_id='run-2',
            access=access_for_test("operator"),
            link_type='report.primary',
            latest_only=True,
        ),
        call(
            namespace='moonmind',
            workflow_id='mm:wf-1',
            run_id='run-2',
            access=access_for_test("operator"),
            link_type='report.summary',
            latest_only=True,
        ),
        call(
            namespace='moonmind',
            workflow_id='mm:wf-1',
            run_id='run-2',
            access=access_for_test("operator"),
            link_type='report.structured',
            latest_only=True,
        ),
        call(
            namespace='moonmind',
            workflow_id='mm:wf-1',
            run_id='run-2',
            access=access_for_test("operator"),
            link_type='report.evidence',
            latest_only=True,
        ),
    ]
    assert payload['reportProjection'] == {'hasReport': False}

def test_describe_execution_report_projection_ignores_incomplete_report_artifacts() -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    record = _build_execution_record()
    mock_service.describe_execution.return_value = record
    app.dependency_overrides[_get_service] = lambda: mock_service
    app.dependency_overrides[get_async_session] = lambda: SimpleNamespace(
        get=AsyncMock(return_value=None),
        rollback=AsyncMock(),
    )
    _override_temporal_client(app)
    _override_user_dependencies(app, is_superuser=True)

    pending_primary = SimpleNamespace(
        artifact_id='art-primary-pending',
        status=TemporalArtifactStatus.PENDING_UPLOAD,
        sha256='sha-primary-pending',
        size_bytes=256,
        content_type='text/markdown',
        encryption=TemporalArtifactEncryption.NONE,
        metadata_json={'report_type': 'security_pentest_report', 'report_scope': 'final'},
    )
    pending_summary = SimpleNamespace(
        artifact_id='art-summary-pending',
        status=TemporalArtifactStatus.PENDING_UPLOAD,
        sha256='sha-summary-pending',
        size_bytes=64,
        content_type='application/json',
        encryption=TemporalArtifactEncryption.NONE,
        metadata_json={'report_type': 'security_pentest_report', 'report_scope': 'final'},
    )
    artifact_service = SimpleNamespace(
        list_for_execution=AsyncMock(
            side_effect=[[pending_primary], [pending_summary], [], []]
        )
    )

    with patch(
        'api_service.api.routers.executions.get_temporal_artifact_service',
        return_value=artifact_service,
    ):
        with TestClient(app) as test_client:
            response = test_client.get('/api/executions/mm:wf-1')

    assert response.status_code == 200
    payload = response.json()
    assert artifact_service.list_for_execution.await_args_list == [
        call(
            namespace='moonmind',
            workflow_id='mm:wf-1',
            run_id='run-2',
            access=access_for_test("operator"),
            link_type='report.primary',
            latest_only=True,
        ),
        call(
            namespace='moonmind',
            workflow_id='mm:wf-1',
            run_id='run-2',
            access=access_for_test("operator"),
            link_type='report.summary',
            latest_only=True,
        ),
        call(
            namespace='moonmind',
            workflow_id='mm:wf-1',
            run_id='run-2',
            access=access_for_test("operator"),
            link_type='report.structured',
            latest_only=True,
        ),
        call(
            namespace='moonmind',
            workflow_id='mm:wf-1',
            run_id='run-2',
            access=access_for_test("operator"),
            link_type='report.evidence',
            latest_only=True,
        ),
    ]
    assert payload['reportProjection'] == {'hasReport': False}

def test_describe_execution_hydrates_provider_profile_metadata() -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    record = _build_execution_record()
    record.parameters = {"profileId": "profile:gemini-default"}
    mock_service.describe_execution.return_value = record
    app.dependency_overrides[_get_service] = lambda: mock_service
    app.dependency_overrides[get_async_session] = lambda: SimpleNamespace(
        get=AsyncMock(
            return_value=SimpleNamespace(
                provider_id="google",
                provider_label="Google",
            )
        ),
        rollback=AsyncMock(),
    )
    _override_temporal_client(app)
    _override_user_dependencies(app, is_superuser=True)

    with TestClient(app) as test_client:
        response = test_client.get("/api/executions/mm:wf-1")

    assert response.status_code == 200
    payload = response.json()
    assert payload["profileId"] == "profile:gemini-default"
    assert payload["providerId"] == "google"
    assert payload["providerLabel"] == "Google"
    app.dependency_overrides.clear()

def test_describe_execution_falls_back_to_managed_run_store_agent_run_id(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    test_client, service, user = client
    record = _build_execution_record(owner_id=str(user.id))
    record.memo = {"title": "Temporal task", "summary": "Waiting on review."}
    record.parameters = {}
    record.search_attributes = {
        "mm_owner_id": str(user.id),
        "mm_owner_type": "user",
        "mm_entry": "run",
    }
    service.describe_execution.return_value = record

    to_thread_calls: list[tuple[object, tuple[object, ...], dict[str, object]]] = []

    async def _fake_to_thread(
        func: object, /, *args: object, **kwargs: object
    ) -> dict[str, str]:
        to_thread_calls.append((func, args, kwargs))
        return {"mm:wf-1": "550e8400-e29b-41d4-a716-446655440000"}

    with patch(
        "api_service.api.routers.executions.asyncio.to_thread",
        new=_fake_to_thread,
    ):
        response = test_client.get("/api/executions/mm:wf-1")

    assert response.status_code == 200
    assert "task" + "RunId" not in response.json()
    assert response.json()["agentRunId"] == "550e8400-e29b-41d4-a716-446655440000"
    assert len(to_thread_calls) == 1
    assert to_thread_calls[0][1] == (("mm:wf-1",),)

def test_request_rerun_update_response_includes_continue_as_new_cause() -> None:
    for test_client, service in _client_with_service():
        service.describe_execution.return_value = _build_execution_record(
            has_workflow_input_snapshot=False
        )
        service.update_execution.return_value = {
            "accepted": True,
            "applied": "continue_as_new",
            "message": "Rerun requested. Execution continued as new run.",
            "continue_as_new_cause": "manual_rerun",
        }

        response = test_client.post(
            "/api/executions/mm:wf-1/update",
            json={
                "updateName": "RequestRerun",
                "idempotencyKey": "rerun-1",
            },
        )

        assert response.status_code == 200
        assert response.json()["continueAsNewCause"] == "manual_rerun"

def test_request_rerun_update_redirects_response_to_created_rerun_execution() -> None:
    for test_client, service in _client_with_service():
        source_record = _build_execution_record(has_workflow_input_snapshot=False)
        rerun_record = _build_execution_record()
        rerun_record.workflow_id = "mm:rerun-created"
        rerun_record.run_id = "run-rerun"
        rerun_record.memo = {
            **rerun_record.memo,
            "latest_temporal_run_id": "run-rerun",
        }
        service.describe_execution.side_effect = [source_record, rerun_record]
        service.update_execution.return_value = {
            "accepted": True,
            "applied": "continue_as_new",
            "message": "Rerun requested. New execution created.",
            "continue_as_new_cause": "manual_rerun",
            "workflow_id": "mm:rerun-created",
        }

        response = test_client.post(
            "/api/executions/mm:wf-1/update",
            json={
                "updateName": "RequestRerun",
                "idempotencyKey": "rerun-1",
            },
        )

        assert response.status_code == 200
        body = response.json()
        assert body["execution"]["workflowId"] == "mm:rerun-created"
        assert body["execution"]["redirectPath"] == (
            "/workflows/mm:rerun-created?source=temporal"
        )
        assert service.describe_execution.await_args_list[-1].args == (
            "mm:rerun-created",
        )


@pytest.mark.asyncio
async def test_request_rerun_update_flushes_snapshot_reuse_before_serializing_response(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_url = f"sqlite+aiosqlite:///{tmp_path}/rerun_update_response.db"
    engine = create_async_engine(db_url, future=True)
    session_factory = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    try:
        async with session_factory() as session:
            service = TemporalExecutionService(session)
            service._client_adapter.start_workflow = AsyncMock(
                return_value=SimpleNamespace(run_id="run-source")
            )
            service._client_adapter.cancel_workflow = AsyncMock()
            service._client_adapter.update_workflow = AsyncMock()

            user = SimpleNamespace(
                id=uuid4(),
                email="rerun@example.com",
                is_active=True,
                is_superuser=False,
            )
            created = await service.create_execution(
                workflow_type="MoonMind.UserWorkflow",
                owner_id=user.id,
                title="Rerun source",
                input_artifact_ref=None,
                plan_artifact_ref=None,
                manifest_artifact_ref=None,
                failure_policy=None,
                initial_parameters={"workflow": {"instructions": "Do the work."}},
                idempotency_key=None,
            )
            source_workflow_id = created.workflow_id
            await service.record_terminal_state(
                workflow_id=source_workflow_id,
                state="canceled",
                close_status="canceled",
                summary="terminal source",
            )

            session.add(
                TemporalArtifact(
                    artifact_id="art_snapshot_route_flush",
                    storage_key="tests/art_snapshot_route_flush.json",
                    storage_backend=TemporalArtifactStorageBackend.S3,
                    encryption=TemporalArtifactEncryption.NONE,
                    status=TemporalArtifactStatus.COMPLETE,
                    retention_class=TemporalArtifactRetentionClass.LONG,
                    redaction_level=TemporalArtifactRedactionLevel.NONE,
                    upload_mode=TemporalArtifactUploadMode.SINGLE_PUT,
                    metadata_json={},
                )
            )
            source_records = []
            for record_type in (
                TemporalExecutionCanonicalRecord,
                TemporalExecutionRecord,
            ):
                source_record = await session.get(record_type, source_workflow_id)
                assert source_record is not None
                source_record.memo = {
                    **dict(source_record.memo or {}),
                    "task_input_snapshot_ref": "art_snapshot_route_flush",
                    "task_input_snapshot_version": 1,
                    "task_input_snapshot_source_kind": "create",
                }
                source_record.artifact_refs = [
                    *list(source_record.artifact_refs or []),
                    "art_snapshot_route_flush",
                ]
                source_records.append(source_record)
            await session.commit()
            for source_record in source_records:
                await session.refresh(source_record)

            monkeypatch.setattr(
                "api_service.api.routers.executions._exact_rerun_parameters_from_snapshot",
                AsyncMock(return_value=None),
            )
            response = await update_execution_route(
                workflow_id=source_workflow_id,
                payload=UpdateExecutionRequest(updateName="RequestRerun"),
                response=Response(),
                service=service,
                session=session,
                user=user,
                _actions_enabled=None,
            )

        assert response.accepted is True
        assert response.execution.workflow_id != source_workflow_id
        assert response.execution.redirect_path == (
            f"/workflows/{response.execution.workflow_id}?source=temporal"
        )
    finally:
        await engine.dispose()


def test_request_rerun_update_snapshot_hydrates_instructions_from_input_artifact(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = FastAPI()
    app.include_router(router)
    service = AsyncMock()
    source_record = _build_execution_record(has_workflow_input_snapshot=False)
    rerun_record = _build_execution_record(has_workflow_input_snapshot=False)
    rerun_record.workflow_id = "mm:rerun-created"
    rerun_record.run_id = "run-rerun"
    rerun_record.input_ref = "art-full-input"
    rerun_record.parameters = {
        "repository": "Moon/Mind",
        "targetRuntime": "codex_cli",
        "workflow": {
            "title": "Hydrated rerun",
            "steps": [
                {"id": "step-1", "title": "First"},
                {"id": "step-2", "title": "Second"},
            ],
        },
    }
    service.describe_execution.side_effect = [source_record, rerun_record]
    service.update_execution.return_value = {
        "accepted": True,
        "applied": "continue_as_new",
        "message": "Rerun requested. New execution created.",
        "continue_as_new_cause": "manual_rerun",
        "workflow_id": "mm:rerun-created",
    }
    app.dependency_overrides[_get_service] = lambda: service
    _override_temporal_client(app)
    user = _override_user_dependencies(app, is_superuser=True)
    session = AsyncMock()
    app.dependency_overrides[get_async_session] = lambda: session
    monkeypatch.setattr(settings.temporal_dashboard, "actions_enabled", True)
    monkeypatch.setattr(
        settings.temporal_dashboard, "temporal_workflow_editing_enabled", True
    )
    artifact_payload = {
        "repository": "Moon/Mind",
        "targetRuntime": "codex_cli",
        "workflow": {
            "title": "Hydrated rerun",
            "instructions": "Top-level rerun instructions.",
            "steps": [
                {
                    "id": "step-1",
                    "title": "First",
                    "instructions": "First step instructions.",
                },
                {
                    "id": "step-2",
                    "title": "Second",
                    "instructions": "Second step instructions.",
                },
            ],
        },
    }
    artifact_service = SimpleNamespace(
        read=AsyncMock(
            return_value=(
                SimpleNamespace(artifact_id="art-full-input"),
                json.dumps(artifact_payload).encode("utf-8"),
            )
        )
    )
    monkeypatch.setattr(
        "api_service.api.routers.executions.get_temporal_artifact_service",
        _caller_owned_artifact_factory(artifact_service),
    )
    captured_workflow_payload: dict[str, object] = {}

    async def _persist_snapshot(**kwargs) -> str:
        captured_workflow_payload.update(kwargs["task_payload"])
        target_record = kwargs["record"]
        target_record.memo = {
            **dict(target_record.memo or {}),
            "task_input_snapshot_ref": "art_snapshot_hydrated",
            "task_input_snapshot_version": 1,
            "task_input_snapshot_source_kind": "rerun",
        }
        return "art_snapshot_hydrated"

    persist_mock = AsyncMock(side_effect=_persist_snapshot)
    monkeypatch.setattr(
        "api_service.api.routers.executions._persist_original_workflow_input_snapshot",
        persist_mock,
    )

    with TestClient(app) as test_client:
        response = test_client.post(
            "/api/executions/mm:wf-1/update",
            json={
                "updateName": "RequestRerun",
                "idempotencyKey": "rerun-1",
                "inputArtifactRef": "artifact://input/art-full-input",
                "parametersPatch": rerun_record.parameters,
            },
        )

    assert response.status_code == 200
    artifact_service.read.assert_awaited()
    assert all(
        read.kwargs
        == {
            "artifact_id": "art-full-input",
            "access": access_for_test(str(user.id)),
        }
        for read in artifact_service.read.await_args_list
    )
    persist_mock.assert_awaited_once()
    assert captured_workflow_payload["instructions"] == "Top-level rerun instructions."
    steps = captured_workflow_payload["steps"]
    assert steps[0]["instructions"] == "First step instructions."
    assert steps[1]["instructions"] == "Second step instructions."
    session.commit.assert_awaited_once()


def test_exact_rerun_restores_publish_policy_from_authoritative_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = FastAPI()
    app.include_router(router)
    service = AsyncMock()
    source_record = _build_execution_record(
        state=MoonMindWorkflowState.FAILED,
        has_workflow_input_snapshot=False,
    )
    source_record.workflow_id = "mm:wf-1"
    source_record.run_id = "run-source"
    source_record.parameters = {
        "publishMode": "none",
        "workflow": {"runtime": {"mode": "claude_code"}},
    }
    source_record.memo = {
        **dict(source_record.memo or {}),
        "task_input_snapshot_ref": "art-snapshot-source",
        "task_input_snapshot_version": 1,
        "task_input_snapshot_source_kind": "create",
    }
    rerun_record = _build_execution_record()
    rerun_record.workflow_id = "mm:rerun-created"
    rerun_record.run_id = "run-rerun"
    service.describe_execution.side_effect = [source_record, rerun_record]
    service.update_execution.return_value = {
        "accepted": True,
        "applied": "continue_as_new",
        "message": "Rerun requested. New execution created.",
        "continue_as_new_cause": "manual_rerun",
        "workflow_id": "mm:rerun-created",
    }
    app.dependency_overrides[_get_service] = lambda: service
    _override_temporal_client(app)
    app.dependency_overrides[get_instance_access] = lambda: OperatorAdmission(
        via="loopback"
    )
    app.dependency_overrides[executions_module.get_artifact_access] = (
        lambda: access_for_test("operator")
    )
    session = AsyncMock()
    app.dependency_overrides[get_async_session] = lambda: session
    monkeypatch.setattr(settings.temporal_dashboard, "actions_enabled", True)
    monkeypatch.setattr(
        settings.temporal_dashboard, "temporal_workflow_editing_enabled", True
    )
    artifact_service = SimpleNamespace(
        read=AsyncMock(
            return_value=(
                SimpleNamespace(artifact_id="art-snapshot-source"),
                json.dumps(
                    {
                        "snapshotVersion": 1,
                        "draft": {
                            "repository": "g3-qrtr/crash_server_main",
                            "targetRuntime": "claude_code",
                            "requiredCapabilities": ["claude_code", "git", "gh"],
                            "workflow": {
                                "instructions": "Resolve pull request 789.",
                                "runtime": {"mode": "claude_code"},
                                "publish": {
                                    "mode": "none",
                                    "mergeAutomation": {
                                        "enabled": True,
                                        "finishMode": "fix_only",
                                        "reviewLoop": {
                                            "enabled": True,
                                            "provider": "codex",
                                        },
                                    },
                                },
                            },
                        },
                    }
                ).encode("utf-8"),
            )
        )
    )
    monkeypatch.setattr(
        "api_service.api.routers.executions.get_temporal_artifact_service",
        _caller_owned_artifact_factory(artifact_service),
    )
    reuse_snapshot = AsyncMock(return_value="art-snapshot-source")
    monkeypatch.setattr(
        "api_service.api.routers.executions._reuse_original_task_input_snapshot_from_source",
        reuse_snapshot,
    )

    with TestClient(app) as test_client:
        response = test_client.post(
            "/api/executions/mm:wf-1/update",
            json={"updateName": "RequestRerun"},
        )

    assert response.status_code == 200
    parameters_patch = service.update_execution.await_args.kwargs[
        "parameters_patch"
    ]
    assert parameters_patch["publishMode"] == "none"
    assert parameters_patch["workflow"]["publish"] == {
        "mode": "none",
        "mergeAutomation": {
            "enabled": True,
            "finishMode": "fix_only",
            "reviewLoop": {"enabled": True, "provider": "codex"},
        },
    }
    assert parameters_patch["workflow"]["recovery"] == {
        "kind": "exact_full_rerun",
        "sourceWorkflowId": "mm:wf-1",
        "sourceRunId": "run-source",
    }
    artifact_service.read.assert_awaited_once_with(
        artifact_id="art-snapshot-source",
        access=access_for_test("operator"),
    )
    reuse_snapshot.assert_awaited_once()


def test_exact_rerun_reuses_snapshot_tool_and_skill_steps_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MoonLadderStudios/MoonMind#5623: a typed Tool step keeps its identity."""

    source = {
        "kind": "preset-derived",
        "presetSlug": "lookup-preset",
        "presetDigest": "digest-lookup",
        "includePath": ["lookup-preset"],
        "originalStepId": "lookup",
    }
    steps = [
        {
            "id": "tpl:lookup-preset:1:01",
            "title": "Look up record",
            "type": "tool",
            "repositoryOperation": "read",
            "instructions": "Look up alpha.",
            "tool": {
                "type": "tool",
                "id": "jira.get_issue",
                "inputs": {
                    "issueKey": "MM-5623",
                    "fields": ["summary"],
                    "limit": 3,
                    "expand": False,
                },
                "requiredCapabilities": ["jira"],
            },
            "inputAttachments": [
                {
                    "artifactId": "art-tool-step",
                    "filename": "context.png",
                    "contentType": "image/png",
                    "sizeBytes": 12,
                }
            ],
            "source": source,
        },
        {
            "id": "tpl:lookup-preset:1:02",
            "title": "Summarize record",
            "type": "skill",
            "instructions": "Summarize alpha.",
            "skill": {
                "id": "demo.summarize",
                "inputs": {"topic": "Authored topic"},
                "inputContractDigest": "sha256:summarize-contract",
            },
            "source": {**source, "originalStepId": "summarize"},
        },
    ]
    snapshot = _build_original_workflow_input_snapshot_payload(
        source_kind="create",
        payload={
            "repository": "MoonLadderStudios/MoonMind",
            "targetRuntime": "codex_cli",
        },
        task_payload={
            "instructions": "Look up and summarize the record.",
            "runtime": {"mode": "codex_cli"},
            "publish": {"mode": "none"},
            "steps": copy.deepcopy(steps),
        },
    )
    assert snapshot["draft"]["workflow"]["steps"] == steps

    app = FastAPI()
    app.include_router(router)
    service = AsyncMock()
    source_record = _build_execution_record(
        state=MoonMindWorkflowState.FAILED,
        has_workflow_input_snapshot=False,
    )
    source_record.workflow_id = "mm:wf-tool-steps"
    source_record.run_id = "run-source"
    source_record.parameters = {"workflow": {"runtime": {"mode": "codex_cli"}}}
    source_record.memo = {
        **dict(source_record.memo or {}),
        "task_input_snapshot_ref": "art-snapshot-tool-steps",
        "task_input_snapshot_version": 1,
        "task_input_snapshot_source_kind": "create",
    }
    rerun_record = _build_execution_record()
    rerun_record.workflow_id = "mm:rerun-tool-steps"
    rerun_record.run_id = "run-rerun"
    service.describe_execution.side_effect = [source_record, rerun_record]
    service.update_execution.return_value = {
        "accepted": True,
        "applied": "continue_as_new",
        "message": "Rerun requested. New execution created.",
        "continue_as_new_cause": "manual_rerun",
        "workflow_id": "mm:rerun-tool-steps",
    }
    app.dependency_overrides[_get_service] = lambda: service
    _override_temporal_client(app)
    app.dependency_overrides[get_instance_access] = lambda: OperatorAdmission(
        via="loopback"
    )
    app.dependency_overrides[executions_module.get_artifact_access] = (
        lambda: access_for_test("operator")
    )
    db_session = AsyncMock()
    app.dependency_overrides[get_async_session] = lambda: db_session
    monkeypatch.setattr(settings.temporal_dashboard, "actions_enabled", True)
    monkeypatch.setattr(
        settings.temporal_dashboard, "temporal_workflow_editing_enabled", True
    )
    artifact_service = SimpleNamespace(
        read=AsyncMock(
            return_value=(
                SimpleNamespace(artifact_id="art-snapshot-tool-steps"),
                json.dumps(snapshot).encode("utf-8"),
            )
        )
    )
    monkeypatch.setattr(
        "api_service.api.routers.executions.get_temporal_artifact_service",
        _caller_owned_artifact_factory(artifact_service),
    )
    monkeypatch.setattr(
        "api_service.api.routers.executions._reuse_original_task_input_snapshot_from_source",
        AsyncMock(return_value="art-snapshot-tool-steps"),
    )

    with TestClient(app) as test_client:
        response = test_client.post(
            "/api/executions/mm:wf-tool-steps/update",
            json={"updateName": "RequestRerun"},
        )

    assert response.status_code == 200
    parameters_patch = service.update_execution.await_args.kwargs["parameters_patch"]
    assert parameters_patch["workflow"]["steps"] == steps


def test_exact_rerun_rejects_incomplete_dynamic_skill_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Replay mm:2eece4f3 at exact-rerun admission before agent execution."""

    app = FastAPI()
    app.include_router(router)
    service = AsyncMock()
    source_record = _build_execution_record(
        state=MoonMindWorkflowState.FAILED,
        has_workflow_input_snapshot=False,
    )
    source_record.workflow_id = "mm:2eece4f3-6582-4919-a995-b9f084079444"
    source_record.run_id = "01a04c48-aef2-78ca-8204-bfa109157133"
    remediation_loop = {
        "kind": "remediation_loop",
        "loopId": "issue-implementation-remediation",
        "remediationTool": {
            "type": "agent_runtime",
            "name": "auto",
            "inputs": {"selectedSkill": "remediate-issue"},
        },
        "verificationTool": {
            "type": "agent_runtime",
            "name": "auto",
            "inputs": {"selectedSkill": "moonspec-verify"},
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
    workflow = {
        "runtime": {"mode": "omnigent"},
        "steps": [
            {
                "id": "verify",
                "skill": {"id": "moonspec-verify"},
            },
            {
                "id": "remediation-loop",
                "skill": {"id": "auto"},
                "annotations": {"remediationLoop": remediation_loop},
            },
        ],
    }
    source_record.parameters = {
        "targetRuntime": "omnigent",
        "workflow": workflow,
        "resolvedSkillsetRef": "art_old_skill_snapshot",
        "omnigentExecutionPlan": {
            "planRef": "omnigent-execution-plan:sha256:" + "a" * 64,
            "planDigest": "sha256:" + "a" * 64,
            "planArtifactRef": "art_old_plan",
            "taskInputSnapshotRef": "art_old_input",
            "taskInputSnapshotDigest": "sha256:" + "b" * 64,
        },
    }
    source_record.memo = {
        **dict(source_record.memo or {}),
        "task_input_snapshot_ref": "art_authoritative_input",
        "task_input_snapshot_version": 1,
        "task_input_snapshot_source_kind": "create",
    }
    service.describe_execution.return_value = source_record
    app.dependency_overrides[_get_service] = lambda: service
    _override_temporal_client(app)
    _override_user_dependencies(app, is_superuser=True)
    session = AsyncMock()
    app.dependency_overrides[get_async_session] = lambda: session
    monkeypatch.setattr(settings.temporal_dashboard, "actions_enabled", True)
    monkeypatch.setattr(
        settings.temporal_dashboard, "temporal_workflow_editing_enabled", True
    )
    artifact_service = SimpleNamespace(
        read=AsyncMock(
            return_value=(
                SimpleNamespace(artifact_id="art_authoritative_input"),
                json.dumps(
                    {
                        "snapshotVersion": 1,
                        "draft": {
                            "targetRuntime": "omnigent",
                            "workflow": workflow,
                        },
                    }
                ).encode("utf-8"),
            )
        )
    )
    monkeypatch.setattr(
        "api_service.api.routers.executions.get_temporal_artifact_service",
        _caller_owned_artifact_factory(artifact_service),
    )
    service.update_execution.side_effect = (
        TemporalExecutionRerunSkillSnapshotError(
            "Exact rerun preserves the original immutable Skill snapshot, but "
            "that snapshot does not contain every Skill declared by the "
            "authored workflow. Create a new workflow to explicitly re-resolve "
            "Skill authority.",
            code="exact_rerun_skill_snapshot_incomplete",
            missing_skills=["remediate-issue"],
        )
    )

    with TestClient(app) as test_client:
        response = test_client.post(
            f"/api/executions/{source_record.workflow_id}/update",
            json={"updateName": "RequestRerun"},
        )

    assert response.status_code == 409
    assert response.json()["detail"] == {
        "code": "exact_rerun_skill_snapshot_incomplete",
        "message": (
            "Exact rerun preserves the original immutable Skill snapshot, but "
            "that snapshot does not contain every Skill declared by the "
            "authored workflow. Create a new workflow to explicitly re-resolve "
            "Skill authority."
        ),
        "missingSkills": ["remediate-issue"],
        "nextAction": "create_fresh_workflow",
    }
    artifact_service.read.assert_awaited_once_with(
        artifact_id="art_authoritative_input",
        access=access_for_test("operator"),
    )
    service.update_execution.assert_awaited_once()
    assert service.update_execution.await_args.kwargs["parameters_patch"][
        "resolvedSkillsetRef"
    ] == "art_old_skill_snapshot"


@pytest.mark.parametrize("retryable", [False, True])
def test_exact_rerun_returns_actionable_stale_plan_conflict(
    monkeypatch: pytest.MonkeyPatch, retryable: bool,
) -> None:
    app = FastAPI()
    app.include_router(router)
    service = AsyncMock()
    source_record = _build_execution_record(
        state=MoonMindWorkflowState.FAILED,
        has_workflow_input_snapshot=False,
    )
    source_record.parameters = {
        "targetRuntime": "omnigent",
        "workflow": {"instructions": "Retry the original task."},
        "omnigentExecutionPlan": {
            "planRef": "omnigent-execution-plan:sha256:" + "a" * 64,
            "planDigest": "sha256:" + "a" * 64,
            "planArtifactRef": "art_old_plan",
            "taskInputSnapshotRef": "art_old_input",
            "taskInputSnapshotDigest": "sha256:" + "b" * 64,
        },
    }
    service.describe_execution.return_value = source_record
    service.update_execution.side_effect = TemporalExecutionRerunPlanError(
        "Exact rerun preserves the original Omnigent execution plan, but that "
        "plan targets a server build that is no longer deployed. Use Edit for "
        "rerun to compile fresh runtime authority.", retryable=retryable,
    )
    app.dependency_overrides[_get_service] = lambda: service
    _override_temporal_client(app)
    _override_user_dependencies(app, is_superuser=True)

    async def override_session() -> AsyncMock:
        return AsyncMock()

    app.dependency_overrides[get_async_session] = override_session
    monkeypatch.setattr(settings.temporal_dashboard, "actions_enabled", True)
    monkeypatch.setattr(
        settings.temporal_dashboard,
        "temporal_workflow_editing_enabled",
        True,
    )

    with TestClient(app) as test_client:
        response = test_client.post(
            f"/api/executions/{source_record.workflow_id}/update",
            json={"updateName": "RequestRerun"},
        )

    assert response.status_code == 409
    assert response.json()["detail"] == {
        "code": "exact_rerun_execution_plan_stale",
        "message": (
            "Exact rerun preserves the original Omnigent execution plan, but "
            "that plan targets a server build that is no longer deployed. Use "
            "Edit for rerun to compile fresh runtime authority."
        ),
        "nextAction": "retry" if retryable else "edit_for_rerun",
    }


@pytest.mark.parametrize("retryable", [False, True])
def test_direct_rerun_rejects_stale_plan_before_execution_creation(
    monkeypatch: pytest.MonkeyPatch, retryable: bool,
) -> None:
    app = FastAPI()
    app.include_router(router)
    service = AsyncMock()
    source_record = _build_execution_record(
        state=MoonMindWorkflowState.FAILED,
        has_workflow_input_snapshot=False,
    )
    source_record.parameters = {
        "targetRuntime": "omnigent",
        "workflow": {"instructions": "Retry the original task."},
        "omnigentExecutionPlan": {
            "planRef": "omnigent-execution-plan:sha256:" + "a" * 64,
            "planDigest": "sha256:" + "a" * 64,
            "planArtifactRef": "art_old_plan",
            "taskInputSnapshotRef": "art_old_input",
            "taskInputSnapshotDigest": "sha256:" + "b" * 64,
        },
    }
    service.describe_execution.return_value = source_record
    service._full_rerun_parameters = Mock(
        side_effect=TemporalExecutionService._full_rerun_parameters
    )
    service.validate_exact_rerun_execution_plan.side_effect = (
        TemporalExecutionRerunPlanError(
            "Exact rerun preserves the original Omnigent execution plan, but "
            "that plan targets a server build that is no longer deployed. Use "
            "Edit for rerun to compile fresh runtime authority.",
            retryable=retryable,
        )
    )
    app.dependency_overrides[_get_service] = lambda: service
    _override_temporal_client(app)
    _override_user_dependencies(app, is_superuser=True)
    session = AsyncMock()
    session.get.return_value = source_record
    app.dependency_overrides[get_async_session] = lambda: session
    monkeypatch.setattr(settings.temporal_dashboard, "actions_enabled", True)

    with TestClient(app) as test_client:
        response = test_client.post(
            f"/api/executions/{source_record.workflow_id}/rerun"
        )

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == (
        "exact_rerun_execution_plan_stale"
    )
    service.validate_exact_rerun_execution_plan.assert_awaited_once()
    assert response.json()["detail"]["nextAction"] == ("retry" if retryable else "edit_for_rerun")
    service.create_execution.assert_not_awaited()


def test_direct_rerun_commits_snapshot_lineage_before_serialization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression for mm:f724a9b2's rerun returning 500 after creation."""
    app = FastAPI()
    app.include_router(router)
    service = AsyncMock()
    source_record = _build_execution_record(state=MoonMindWorkflowState.FAILED)
    source_record.owner_type = SimpleNamespace(value="user")
    source_record.input_ref = None
    source_record.parameters = {
        "targetRuntime": "omnigent",
        "workflow": {"instructions": "Retry the original task."},
        "omnigentExecutionPlan": {
            "planRef": "omnigent-execution-plan:sha256:" + "a" * 64,
            "planDigest": "sha256:" + "a" * 64,
            "planArtifactRef": "art_original_plan",
            "taskInputSnapshotRef": "art_original_input",
            "taskInputSnapshotDigest": "sha256:" + "b" * 64,
        },
    }
    rerun_record = _build_execution_record(state=MoonMindWorkflowState.INITIALIZING)
    rerun_record.workflow_id = "mm:created-rerun"
    rerun_record.run_id = "run-created-rerun"
    service.describe_execution.return_value = source_record
    service._full_rerun_parameters = Mock(
        side_effect=TemporalExecutionService._full_rerun_parameters
    )
    service.create_execution.return_value = rerun_record
    app.dependency_overrides[_get_service] = lambda: service
    _override_temporal_client(app)
    user = _override_user_dependencies(app, is_superuser=True)
    session = AsyncMock()
    session.get.return_value = source_record
    app.dependency_overrides[get_async_session] = lambda: session
    monkeypatch.setattr(settings.temporal_dashboard, "actions_enabled", True)
    reuse_snapshot = AsyncMock(return_value="art_snapshot_1")
    monkeypatch.setattr(
        executions_module,
        "_reuse_original_task_input_snapshot_from_source",
        reuse_snapshot,
    )
    serialized = _serialize_execution(rerun_record, user=user)

    def serialize_after_snapshot_commit(record: Any, **_kwargs: Any):
        session.commit.assert_awaited_once()
        session.refresh.assert_awaited_once_with(record)
        return serialized

    monkeypatch.setattr(
        executions_module,
        "_serialize_execution",
        serialize_after_snapshot_commit,
    )

    with TestClient(app) as test_client:
        response = test_client.post(
            f"/api/executions/{source_record.workflow_id}/rerun"
        )

    assert response.status_code == 201
    assert response.json()["workflowId"] == "mm:created-rerun"
    reuse_snapshot.assert_awaited_once()


def test_task_input_snapshot_artifact_id_strips_input_prefix_without_scheme() -> None:
    assert _artifact_id_from_ref("input/art-full-input") == "art-full-input"
    assert _artifact_id_from_ref("artifact://input/art-full-input") == "art-full-input"
    assert _artifact_id_from_ref("artifact:art-full-input") == "art-full-input"


def test_task_input_snapshot_merge_preserves_step_deletions() -> None:
    merged = merge_workflow_input(
        {
            "steps": [
                {"id": "step-1", "title": "First", "instructions": "Original first"},
                {"id": "step-2", "title": "Second", "instructions": "Original second"},
            ]
        },
        {"steps": [{"id": "step-1", "title": "First edited"}]},
    )

    assert merged["steps"] == [
        {"id": "step-1", "title": "First edited", "instructions": "Original first"}
    ]


def test_original_task_input_snapshot_payload_preserves_mm639_authored_fields() -> None:
    task_payload = _mm639_authored_task_payload()

    payload = _build_original_workflow_input_snapshot_payload(
        source_kind="create",
        payload={
            "repository": "MoonLadderStudios/MoonMind",
            "targetRuntime": "codex_cli",
            "requiredCapabilities": ["git", "jira"],
        },
        task_payload=task_payload,
        attachment_refs=[
            {
                "artifactId": "art-objective",
                "targetKind": "objective",
            },
            {
                "artifactId": "art-step",
                "targetKind": "step",
                "stepId": "step-2",
                "stepOrdinal": 1,
            },
        ],
    )

    authored = payload["draft"]["authoredWorkflowInput"]
    assert authored["traceability"]["jiraIssueKey"] == "MM-639"
    assert authored["objective"]["instructions"] == (
        "Preserve the original authored task input for MM-639."
    )
    assert authored["objective"]["inputAttachments"][0]["artifactId"] == (
        "art-objective"
    )
    assert authored["runtime"] == task_payload["runtime"]
    assert authored["publish"] == task_payload["publish"]
    assert authored["repository"] == "MoonLadderStudios/MoonMind"
    assert authored["branch"] == "feature/mm-639"
    assert authored["dependencyDeclarations"] == ["MM-638"]
    assert authored["presetApplicationMetadata"] == task_payload[
        "appliedStepTemplates"
    ]
    assert authored["pinnedPresetBindings"] == task_payload["authoredPresets"]
    assert authored["includeTreeSummary"] == [
        {
            "presetSlug": "jira-orchestrate",
            "presetDigest": None,
            "includedSlug": "jira-fetch",
            "includedDigest": None,
        }
    ]
    assert authored["finalSubmittedOrder"] == [
        {"stepId": "step-1", "ordinal": 0},
        {"stepId": "step-2", "ordinal": 1},
    ]
    assert authored["perStepProvenance"][1] == {
        "stepId": "step-2",
        "ordinal": 1,
        "presetProvenance": task_payload["steps"][1]["presetProvenance"],
    }
    assert authored["detachmentState"] == [
        {"stepId": "step-2", "ordinal": 1, "detached": True}
    ]
    assert authored["steps"][1]["inputAttachments"][0]["artifactId"] == "art-step"
    assert payload["attachmentRefs"][1]["stepId"] == "step-2"


def test_missing_attachment_aware_snapshot_descriptor_is_degraded_explicitly() -> None:
    record = _build_execution_record(
        has_workflow_input_snapshot=False,
    )
    record.parameters = {
        "workflow": {
            "instructions": "Attachment-aware task without a snapshot.",
            "inputAttachments": [
                {
                    "artifactId": "art-objective",
                    "filename": "objective.png",
                    "contentType": "image/png",
                }
            ],
        }
    }

    descriptor = _workflow_input_snapshot_descriptor_from_record(record)

    assert descriptor.available is False
    assert descriptor.reconstruction_mode == "degraded_read_only"
    assert descriptor.disabled_reasons["draft"] == (
        "original_task_input_snapshot_missing"
    )
    assert descriptor.disabled_reasons["attachments"] == (
        "original_task_input_snapshot_missing"
    )


def test_missing_legacy_attachment_ref_snapshot_descriptor_is_degraded() -> None:
    record = _build_execution_record(
        has_workflow_input_snapshot=False,
    )
    record.parameters = {
        "workflow": {
            "instructions": "Legacy attachment-aware task without a snapshot.",
            "attachmentRefs": [
                {
                    "artifactRef": "artifact://input/objective-image",
                    "filename": "objective.png",
                    "contentType": "image/png",
                }
            ],
            "steps": [
                {
                    "id": "inspect",
                    "attachmentRefs": [
                        {
                            "artifactRef": "artifact://input/step-image",
                            "filename": "step.png",
                            "contentType": "image/png",
                        }
                    ],
                }
            ],
        }
    }

    descriptor = _workflow_input_snapshot_descriptor_from_record(record)

    assert descriptor.available is False
    assert descriptor.reconstruction_mode == "degraded_read_only"
    assert descriptor.disabled_reasons["draft"] == (
        "original_task_input_snapshot_missing"
    )
    assert descriptor.disabled_reasons["attachments"] == (
        "original_task_input_snapshot_missing"
    )


def _task_editing_log_events(logger: Mock) -> list[dict[str, object]]:
    return [
        logged.kwargs["extra"]
        for logged in logger.info.call_args_list
        if str(logged.kwargs.get("extra", {}).get("event", "")).startswith(
            "temporal_workflow_editing."
        )
    ]


def test_task_editing_update_route_logs_attempt_and_result() -> None:
    for test_client, service in _client_with_service():
        service.describe_execution.return_value = _build_execution_record(
            state=MoonMindWorkflowState.FAILED
        )
        service.update_execution.return_value = {
            "accepted": True,
            "applied": "continue_as_new",
            "message": "Rerun requested. New execution created.",
        }

        artifact_service = SimpleNamespace(
            read=AsyncMock(
                return_value=(
                    SimpleNamespace(),
                    json.dumps(
                        {"workflow": {"instructions": "Edited instructions."}}
                    ).encode(),
                )
            )
        )
        with (
            patch("api_service.api.routers.executions.logger") as logger,
            patch(
                "api_service.api.routers.executions.get_temporal_artifact_service",
                return_value=artifact_service,
            ),
        ):
            response = test_client.post(
                "/api/executions/mm:wf-1/update",
                json={
                    "updateName": "RequestRerun",
                    "inputArtifactRef": "artifact://input/new",
                    "parametersPatch": {
                        "workflow": {"instructions": "Edited instructions."}
                    },
                },
            )

        assert response.status_code == 200, response.json()
        events = _task_editing_log_events(logger)
        assert [event["event"] for event in events] == [
            "temporal_workflow_editing.submit_attempt",
            "temporal_workflow_editing.submit_result",
        ]
        assert events[0]["update_name"] == "RequestRerun"
        assert events[0]["workflow_type"] == "MoonMind.UserWorkflow"
        assert events[0]["state"] == "failed"
        assert events[1]["result"] == "success"
        assert events[1]["applied"] == "continue_as_new"

def test_task_editing_update_route_logs_failure_reason() -> None:
    for test_client, service in _client_with_service():
        service.describe_execution.return_value = _build_execution_record(
            has_workflow_input_snapshot=False
        )
        service.update_execution.side_effect = TemporalExecutionValidationError(
            "Workflow state changed and rerun is no longer available."
        )

        with patch("api_service.api.routers.executions.logger") as logger:
            response = test_client.post(
                "/api/executions/mm:wf-1/update",
                json={"updateName": "RequestRerun"},
            )

        assert response.status_code == 422
        events = _task_editing_log_events(logger)
        assert events[-1]["event"] == "temporal_workflow_editing.submit_result"
        assert events[-1]["update_name"] == "RequestRerun"
        assert events[-1]["result"] == "failure"
        assert events[-1]["reason"] == "validation"

def test_list_executions_preserves_logical_identity_fields() -> None:
    row = _visibility_row(
        "mm:wf-1",
        status=WorkflowExecutionStatus.COMPLETED,
        mm_state="completed",
        start_time=datetime(2026, 4, 4, 18, 0, tzinfo=UTC),
        close_time=datetime(2026, 4, 4, 19, 0, tzinfo=UTC),
        memo={"continue_as_new_cause": "manual_rerun"},
    )
    row.run_id = "run-2"
    temporal_client = _dashboard_list_temporal_client(
        [row], next_page_token=b"cursor-1"
    )
    app, _service, _session = _dashboard_list_app(temporal_client)

    with TestClient(app) as test_client:
        response = test_client.get("/api/executions")

    assert response.status_code == 200
    payload = response.json()
    assert payload["nextPageToken"] == base64.b64encode(b"cursor-1").decode()
    item = payload["items"][0]
    assert item["workflowId"] == "mm:wf-1"
    assert "taskId" not in item
    assert item["runId"] == "run-2"
    assert "temporalRunId" not in item
    assert item["latestRunView"] is True
    assert item["continueAsNewCause"] == "manual_rerun"
    for detail_only_key in (
        "memo",
        "searchAttributes",
        "inputParameters",
        "taskInstructions",
        "artifactRefs",
        "finishSummary",
        "debugFields",
        "runMetrics",
        "logContext",
    ):
        assert detail_only_key not in item


def test_list_executions_reads_progress_from_persisted_finish_summary() -> None:
    row = _visibility_row(
        "mm:wf-finished",
        status=WorkflowExecutionStatus.COMPLETED,
        mm_state="completed",
        start_time=datetime(2026, 4, 4, 18, 0, tzinfo=UTC),
        close_time=datetime(2026, 4, 4, 19, 0, tzinfo=UTC),
        memo={
            "finishSummary": {
                "progress": {
                    "total": 4,
                    "pending": 0,
                    "ready": 0,
                    "executing": 0,
                    "awaitingExternal": 0,
                    "reviewing": 0,
                    "completed": 4,
                    "failed": 0,
                    "skipped": 0,
                    "canceled": 0,
                    "currentStepTitle": "Verify compact response",
                }
            }
        },
    )
    temporal_client = _dashboard_list_temporal_client([row])
    app, _service, _session = _dashboard_list_app(temporal_client)

    with TestClient(app) as test_client:
        response = test_client.get("/api/executions")

    assert response.status_code == 200
    progress = response.json()["items"][0]["progress"]
    assert progress["total"] == 4
    assert progress["completed"] == 4
    assert progress["currentStepTitle"] == "Verify compact response"


def test_describe_historical_manifest_execution_exposes_lineage_refs_only() -> None:
    """Historical ingest detail exposes lineage refs, not retired policy/counts."""

    for test_client, service in _client_with_service():
        service.describe_execution.return_value = _build_execution_record(
            workflow_type=TemporalWorkflowType.MANIFEST_INGEST
        )

        response = test_client.get("/api/executions/mm:wf-1")

        assert response.status_code == 200
        payload = response.json()
        assert payload["workflowType"] == "MoonMind.ManifestIngest"
        assert payload["manifestArtifactRef"] == "art_manifest_1"
        assert payload["planArtifactRef"] == "art_plan_1"
        assert "executionPolicy" not in payload
        assert "counts" not in payload
        assert "requestedBy" not in payload

def test_describe_execution_enriches_dependency_summaries_without_dunder_dict() -> None:
    for test_client, service in _client_with_service():
        record = _build_execution_record()
        record.parameters = {"workflow": {"dependsOn": ["mm:dep-1"]}}
        service.describe_execution.return_value = record
        service.enrich_dependency_summaries.side_effect = [
            [
                ExecutionDependencySummary(
                    workflow_id="mm:dep-1",
                    title="Dependency",
                    summary="done",
                    state="completed",
                    close_status="completed",
                    workflow_type="MoonMind.UserWorkflow",
                )
            ],
            [
                ExecutionDependencySummary(
                    workflow_id="mm:dep-2",
                    title="Dependent",
                    summary="waiting",
                    state="executing",
                    close_status=None,
                    workflow_type="MoonMind.UserWorkflow",
                )
            ],
        ]
        service.list_dependents.return_value = [
            SimpleNamespace(dependent_workflow_id="mm:dep-2")
        ]

        response = test_client.get("/api/executions/mm:wf-1")

        assert response.status_code == 200
        payload = response.json()
        assert payload["prerequisites"] == [
            {
                "workflowId": "mm:dep-1",
                "title": "Dependency",
                "summary": "done",
                "state": "completed",
                "closeStatus": "completed",
                "workflowType": "MoonMind.UserWorkflow",
                "attentionRequired": False,
            }
        ]
        assert payload["dependents"] == [
            {
                "workflowId": "mm:dep-2",
                "title": "Dependent",
                "summary": "waiting",
                "state": "executing",
                "closeStatus": None,
                "workflowType": "MoonMind.UserWorkflow",
                "attentionRequired": False,
            }
        ]

def test_retired_manifest_update_is_rejected_actionably() -> None:
    """A retired manifest update on a historical row is denied before the service."""

    from moonmind.workflows.temporal.service import TemporalExecutionValidationError

    for test_client, service in _client_with_service():
        service.describe_execution.return_value = _build_execution_record(
            workflow_type=TemporalWorkflowType.MANIFEST_INGEST
        )
        service.update_execution.side_effect = TemporalExecutionValidationError(
            "Update UpdateManifest was retired with MoonMind.ManifestIngest "
            "(MoonLadderStudios/MoonMind#4192) and is no longer supported."
        )

        response = test_client.post(
            "/api/executions/mm:wf-1/update",
            json={
                "updateName": "UpdateManifest",
                "newManifestArtifactRef": "art_manifest_2",
                "mode": "REPLACE_FUTURE",
                "maxConcurrency": 3,
                "nodeIds": ["node-a"],
                "idempotencyKey": "manifest-update-1",
            },
        )

        assert response.status_code == 409
        assert response.json()["detail"]["code"] == "execution_historical"
        service.update_execution.assert_not_awaited()

def test_retired_manifest_status_route_is_gone() -> None:
    # MoonLadderStudios/MoonMind#4192: the manifest-status endpoint is
    # removed with the ManifestIngest product.
    for test_client, service in _client_with_service():
        response = test_client.get("/api/executions/mm:wf-1/manifest-status")

        assert response.status_code in {404, 405}

def test_retired_manifest_nodes_route_is_gone() -> None:
    # MoonLadderStudios/MoonMind#4192: the manifest-nodes endpoint is
    # removed with the ManifestIngest product.
    for test_client, service in _client_with_service():
        response = test_client.get(
            "/api/executions/mm:wf-1/manifest-nodes",
            params={"state": "running", "limit": 25},
        )

        assert response.status_code in {404, 405}

def test_describe_execution_includes_actions_and_debug_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    mock_service.describe_execution.return_value = _build_execution_record(
        state=MoonMindWorkflowState.AWAITING_EXTERNAL
    )
    app.dependency_overrides[_get_service] = lambda: mock_service
    _override_temporal_client(app)
    _override_user_dependencies(app, is_superuser=True)
    monkeypatch.setattr(settings.temporal_dashboard, "actions_enabled", True)
    monkeypatch.setattr(
        settings.temporal_dashboard, "temporal_workflow_editing_enabled", True
    )
    monkeypatch.setattr(settings.temporal_dashboard, "debug_fields_enabled", True)

    with TestClient(app) as test_client:
        response = test_client.get("/api/executions/mm:wf-1")

    assert response.status_code == 200
    body = response.json()
    assert body["dashboardStatus"] == "awaiting_action"
    assert body["waitingReason"] == "Waiting on review."
    assert body["attentionRequired"] is True
    # MoonLadderStudios/MoonMind#5485: nothing in this state reads an
    # approval or message, and Resume needs an operator pause.
    assert body["actions"]["canResume"] is False
    assert body["actions"]["canPause"] is True
    assert body["actions"]["canCancel"] is True
    assert body["actions"]["canReject"] is True
    assert body["actions"]["canBypassDependencies"] is False
    for removed in ("canApprove", "canSendMessage", "canUpdateInputs"):
        assert removed not in body["actions"]
        assert removed not in body["actions"]["disabledReasons"]
    assert body["debugFields"]["workflowId"] == "mm:wf-1"
    assert body["redirectPath"] == "/workflows/mm:wf-1?source=temporal"

def test_describe_execution_exposes_dependency_bypass_action(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    mock_service.describe_execution.return_value = _build_execution_record(
        state=MoonMindWorkflowState.WAITING_ON_DEPENDENCIES
    )
    app.dependency_overrides[_get_service] = lambda: mock_service
    _override_temporal_client(app)
    _override_user_dependencies(app, is_superuser=True)
    monkeypatch.setattr(settings.temporal_dashboard, "actions_enabled", True)

    with TestClient(app) as test_client:
        response = test_client.get("/api/executions/mm:wf-1")

    assert response.status_code == 200
    body = response.json()
    assert body["actions"]["canBypassDependencies"] is True
    assert "canBypassDependencies" not in body["actions"]["disabledReasons"]

@pytest.mark.parametrize(
    "state",
    [
        MoonMindWorkflowState.SCHEDULED,
        MoonMindWorkflowState.WAITING_ON_DEPENDENCIES,
        MoonMindWorkflowState.AWAITING_SLOT,
        MoonMindWorkflowState.PLANNING,
        MoonMindWorkflowState.FINALIZING,
    ],
)
def test_describe_execution_exposes_pause_for_non_terminal_pause_boundaries(
    monkeypatch: pytest.MonkeyPatch,
    state: MoonMindWorkflowState,
) -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    mock_service.describe_execution.return_value = _build_execution_record(state=state)
    app.dependency_overrides[_get_service] = lambda: mock_service
    _override_temporal_client(app)
    _override_user_dependencies(app, is_superuser=True)
    monkeypatch.setattr(settings.temporal_dashboard, "actions_enabled", True)

    with TestClient(app) as test_client:
        response = test_client.get("/api/executions/mm:wf-1")

    assert response.status_code == 200
    body = response.json()
    assert body["state"] == state.value
    assert body["actions"]["canPause"] is True
    assert "canPause" not in body["actions"]["disabledReasons"]

def test_describe_execution_exposes_lifecycle_resume_for_operator_paused_boundary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    record = _build_execution_record(state=MoonMindWorkflowState.EXECUTING)
    record.waiting_reason = "operator_paused"
    record.attention_required = True
    record.memo = {
        **record.memo,
        "waiting_reason": "operator_paused",
        "attention_required": True,
    }
    mock_service.describe_execution.return_value = record
    app.dependency_overrides[_get_service] = lambda: mock_service
    _override_temporal_client(app)
    _override_user_dependencies(app, is_superuser=True)
    monkeypatch.setattr(settings.temporal_dashboard, "actions_enabled", True)

    with TestClient(app) as test_client:
        response = test_client.get("/api/executions/mm:wf-1")

    assert response.status_code == 200
    body = response.json()
    assert body["state"] == "executing"
    assert body["waitingReason"] == "operator_paused"
    assert body["attentionRequired"] is True
    assert body["actions"]["canResume"] is True
    assert body["actions"]["canPause"] is False
    assert "canResume" not in body["actions"]["disabledReasons"]
    assert body["actions"]["disabledReasons"]["canPause"] == "already_paused"

def test_describe_execution_exposes_temporal_workflow_editing_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    record = _build_execution_record(state=MoonMindWorkflowState.EXECUTING)
    record.input_ref = "artifact://input/current"
    record.plan_ref = "artifact://plan/current"
    record.parameters = {
        "targetRuntime": "codex_cli",
        "model": "gpt-5.4",
        "workflow": {"git": {"repository": "Moon/Mind"}},
    }
    mock_service.describe_execution.return_value = record
    app.dependency_overrides[_get_service] = lambda: mock_service
    _override_temporal_client(app)
    _override_user_dependencies(app, is_superuser=True)
    monkeypatch.setattr(settings.temporal_dashboard, "actions_enabled", True)
    monkeypatch.setattr(
        settings.temporal_dashboard,
        "temporal_workflow_editing_enabled",
        True,
    )

    with TestClient(app) as test_client:
        response = test_client.get("/api/executions/mm:wf-1")

    assert response.status_code == 200
    body = response.json()
    assert body["workflowId"] == "mm:wf-1"
    assert body["workflowType"] == "MoonMind.UserWorkflow"
    assert body["inputArtifactRef"] == "artifact://input/current"
    assert body["planArtifactRef"] == "artifact://plan/current"
    assert body["inputParameters"]["targetRuntime"] == "codex_cli"
    # A running workflow keeps its inputs; editing waits for a rerun.
    assert "canUpdateInputs" not in body["actions"]
    assert body["actions"]["canEditForRerun"] is False
    assert body["actions"]["canRerun"] is False

def test_describe_execution_exposes_edit_for_rerun_for_failed_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    mock_service.describe_execution.return_value = _build_execution_record(
        state=MoonMindWorkflowState.FAILED
    )
    app.dependency_overrides[_get_service] = lambda: mock_service
    _override_temporal_client(app)
    _override_user_dependencies(app, is_superuser=True)
    monkeypatch.setattr(settings.temporal_dashboard, "actions_enabled", True)
    monkeypatch.setattr(settings.temporal_dashboard, "temporal_workflow_editing_enabled", True)

    with TestClient(app) as test_client:
        response = test_client.get("/api/executions/mm:wf-1")

    assert response.status_code == 200
    body = response.json()
    assert body["actions"]["canEditForRerun"] is True
    assert body["actions"]["canRerun"] is True


def test_describe_execution_offers_retry_from_step_without_input_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed scheduled run has no input snapshot but can still retry in place."""

    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    record = _build_execution_record(
        state=MoonMindWorkflowState.FAILED, has_workflow_input_snapshot=False
    )
    record.finish_summary_json = {
        "failure": {"stepId": "implement", "stage": "executing"},
        "recoveryManifest": {"failedLogicalStepId": "stale-manifest-step"},
    }
    mock_service.describe_execution.return_value = record
    app.dependency_overrides[_get_service] = lambda: mock_service
    _override_temporal_client(app)
    _override_user_dependencies(app, is_superuser=True)
    monkeypatch.setattr(settings.temporal_dashboard, "actions_enabled", True)
    monkeypatch.setattr(settings.temporal_dashboard, "temporal_workflow_editing_enabled", True)

    with TestClient(app) as test_client:
        response = test_client.get("/api/executions/mm:wf-1")

    assert response.status_code == 200
    body = response.json()
    assert body["actions"]["canRerun"] is False
    assert body["actions"]["canResume"] is False
    assert body["actions"]["canRetryFromStep"] is True
    assert body["retryFromStep"] == {
        "available": True,
        "failedStepId": "implement",
        "sourceRunId": "run-2",
        "disabledReason": None,
    }
    assert "resume" not in body
    assert "recoveryEligibility" not in body


@pytest.mark.parametrize(
    ("state", "memo", "reason"),
    [
        (MoonMindWorkflowState.EXECUTING, {}, "state_not_eligible"),
        (MoonMindWorkflowState.COMPLETED, {}, "state_not_eligible"),
        (
            MoonMindWorkflowState.FAILED,
            {"objectiveParentId": "merge-automation:mm:parent"},
            "child_workflow",
        ),
    ],
)
def test_retry_from_step_capability_is_withheld_with_a_reason(
    state: MoonMindWorkflowState, memo: dict[str, str], reason: str
) -> None:
    record = _build_execution_record(state=state)
    record.memo = {**record.memo, **memo}

    actions = _serialize_execution(record).actions.model_dump(by_alias=True)

    assert actions["canRetryFromStep"] is False
    assert actions["disabledReasons"]["canRetryFromStep"] == reason


def test_retry_from_step_capability_follows_the_submission_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The retry route requires submission, so the capability must not offer it."""

    monkeypatch.setattr(settings.temporal_dashboard, "submit_enabled", False)
    record = _build_execution_record(state=MoonMindWorkflowState.FAILED)

    actions = _serialize_execution(record).actions.model_dump(by_alias=True)

    assert actions["canRetryFromStep"] is False
    assert actions["disabledReasons"]["canRetryFromStep"] == "temporal_submit_disabled"


def _retry_route_app(mock_service: AsyncMock) -> tuple[FastAPI, AsyncMock]:
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[_get_service] = lambda: mock_service
    temporal_client = _override_temporal_client(app)
    _override_user_dependencies(app, is_superuser=True)
    return app, temporal_client


def test_retry_from_step_route_passes_the_step_ledger_to_the_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mock_service = AsyncMock()
    record = _build_execution_record(state=MoonMindWorkflowState.FAILED)
    mock_service.describe_execution.return_value = record
    mock_service.retry_execution_from_step.return_value = {
        "accepted": True,
        "retryFromStep": True,
        "workflowId": "mm:wf-1",
        "runId": "run-3",
        "sourceRunId": "run-2",
        "stepId": "implement",
        "stepTitle": "Implement",
        "message": "Retrying from Implement; earlier steps are kept.",
    }
    ledger = StepLedgerSnapshotModel.model_validate(
        {
            "workflowId": "mm:wf-1",
            "runId": "run-2",
            "steps": [
                {
                    "logicalStepId": "implement",
                    "order": 1,
                    "title": "Implement",
                    "status": "failed",
                    "updatedAt": "2026-10-17T00:00:00Z",
                }
            ],
        }
    )
    load_ledger = AsyncMock(return_value=ledger)
    monkeypatch.setattr(
        "api_service.api.routers.executions._load_execution_step_ledger", load_ledger
    )
    app, _ = _retry_route_app(mock_service)

    with TestClient(app) as test_client:
        response = test_client.post(
            "/api/executions/mm:wf-1/retry-from-step",
            json={"idempotencyKey": "retry-1", "stepId": "implement", "sourceRunId": "run-2"},
        )

    assert response.status_code == 202
    assert response.json()["runId"] == "run-3"
    kwargs = mock_service.retry_execution_from_step.await_args.kwargs
    assert kwargs["step_id"] == "implement"
    assert kwargs["expected_run_id"] == "run-2"
    assert kwargs["idempotency_key"] == "retry-1"
    assert [row["logicalStepId"] for row in kwargs["ledger_rows"]] == ["implement"]


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (
            TemporalExecutionRetryUnavailableError(
                "issue_claim_expired", "The claim expired."
            ),
            "issue_claim_expired",
        ),
        (TemporalExecutionTargetRunChangedError("newer run"), "run_changed"),
    ],
)
def test_retry_from_step_route_reports_refusals_as_conflicts(
    monkeypatch: pytest.MonkeyPatch, error: Exception, reason: str
) -> None:
    mock_service = AsyncMock()
    mock_service.describe_execution.return_value = _build_execution_record(
        state=MoonMindWorkflowState.FAILED
    )
    mock_service.retry_execution_from_step.side_effect = error
    monkeypatch.setattr(
        "api_service.api.routers.executions._load_execution_step_ledger",
        AsyncMock(
            return_value=StepLedgerSnapshotModel.model_validate(
                {"workflowId": "mm:wf-1", "runId": "run-2", "steps": []}
            )
        ),
    )
    app, _ = _retry_route_app(mock_service)

    with TestClient(app) as test_client:
        response = test_client.post(
            "/api/executions/mm:wf-1/retry-from-step",
            json={"idempotencyKey": "retry-1"},
        )

    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["code"] == "retry_from_step_unavailable"
    assert detail["reason"] == reason

def test_describe_execution_exposes_target_attachment_and_recovery_diagnostics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    record = _build_execution_record(state=MoonMindWorkflowState.FAILED)
    record.parameters = {
        "workflow": {
            "instructions": "Review the screenshot.",
            "attachmentRefs": [
                {
                    "artifactRef": "artifact://input/objective-image",
                    "filename": "objective.png",
                    "contentType": "image/png",
                    "sizeBytes": 12345,
                }
            ],
            "steps": [
                {
                    "id": "inspect",
                    "title": "Inspect screenshot",
                    "attachmentRefs": [
                        {
                            "artifactRef": "artifact://input/step-image",
                            "filename": "step.png",
                            "contentType": "image/png",
                        }
                    ],
                }
            ],
        },
        "targetDiagnostics": {
            "targets": [
                {
                    "targetKind": "objective",
                    "refs": [
                        {
                            "refKind": "attachment_manifest",
                            "artifactRef": "artifact://diagnostics/input-manifest",
                        }
                    ],
                },
                {
                    "targetKind": "step",
                    "stepId": "inspect",
                    "failures": [
                        {
                            "phase": "materialization",
                            "message": "Attachment download failed before step execution.",
                            "evidenceRef": "artifact://diagnostics/prepare",
                        },
                        {
                            "phase": "unknown-provider-phase",
                            "message": "Provider returned an unrecognized phase.",
                        }
                    ],
                },
            ],
            "degradedReason": "step_attachment_missing",
        },
    }
    mock_service.describe_execution.return_value = record
    app.dependency_overrides[_get_service] = lambda: mock_service
    _override_temporal_client(app)
    _override_user_dependencies(app, is_superuser=True)
    monkeypatch.setattr(settings.temporal_dashboard, "actions_enabled", True)
    monkeypatch.setattr(settings.temporal_dashboard, "temporal_workflow_editing_enabled", True)

    with TestClient(app) as test_client:
        response = test_client.get("/api/executions/mm:wf-1")

    assert response.status_code == 200
    diagnostics = response.json()["targetDiagnostics"]
    assert diagnostics["degradedReason"] == "step_attachment_missing"
    objective = diagnostics["targets"][0]
    assert objective["targetKind"] == "objective"
    assert objective["label"] == "Task objective"
    assert objective["attachments"][0]["artifactRef"] == "artifact://input/objective-image"
    assert objective["refs"][0]["artifactRef"] == "artifact://diagnostics/input-manifest"
    step = diagnostics["targets"][1]
    assert step["targetKind"] == "step"
    assert step["stepId"] == "inspect"
    assert step["label"] == "Inspect screenshot"
    assert step["attachments"][0]["filename"] == "step.png"
    assert step["failures"][0]["phase"] == "materialization"
    assert step["failures"][1]["phase"] == "degraded"

def test_describe_execution_distinguishes_empty_step_attachment_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    record = _build_execution_record(state=MoonMindWorkflowState.FAILED)
    record.parameters = {
        "workflow": {
            "instructions": "Review the screenshot.",
            "inputAttachments": [
                {
                    "artifactId": "art-objective",
                    "filename": "objective.png",
                    "contentType": "image/png",
                }
            ],
            "steps": [
                {
                    "id": "inspect",
                    "title": "Inspect screenshot",
                    "instructions": "Inspect without a step attachment.",
                }
            ],
        }
    }
    mock_service.describe_execution.return_value = record
    app.dependency_overrides[_get_service] = lambda: mock_service
    _override_temporal_client(app)
    _override_user_dependencies(app, is_superuser=True)
    monkeypatch.setattr(settings.temporal_dashboard, "actions_enabled", True)
    monkeypatch.setattr(settings.temporal_dashboard, "temporal_workflow_editing_enabled", True)

    with TestClient(app) as test_client:
        response = test_client.get("/api/executions/mm:wf-1")

    assert response.status_code == 200
    targets = response.json()["targetDiagnostics"]["targets"]
    objective = next(target for target in targets if target["targetKind"] == "objective")
    step = next(target for target in targets if target["targetKind"] == "step")
    assert objective["attachments"][0]["artifactRef"] == "art-objective"
    assert step["stepId"] == "inspect"
    assert step["attachments"] == []


def test_describe_execution_preserves_generated_context_refs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    record = _build_execution_record(state=MoonMindWorkflowState.FAILED)
    record.parameters = {
        "workflow": {"instructions": "Review prepared context."},
        "targetDiagnostics": {
            "targets": [
                {
                    "targetKind": "objective",
                    "refs": [
                        {
                            "refKind": "generated_context",
                            "artifactRef": "artifact://context/objective",
                        }
                    ],
                }
            ]
        },
    }
    mock_service.describe_execution.return_value = record
    app.dependency_overrides[_get_service] = lambda: mock_service
    _override_temporal_client(app)
    _override_user_dependencies(app, is_superuser=True)
    monkeypatch.setattr(settings.temporal_dashboard, "actions_enabled", True)
    monkeypatch.setattr(settings.temporal_dashboard, "temporal_workflow_editing_enabled", True)

    with TestClient(app) as test_client:
        response = test_client.get("/api/executions/mm:wf-1")

    assert response.status_code == 200
    refs = response.json()["targetDiagnostics"]["targets"][0]["refs"]
    assert refs == [
        {
            "refKind": "generated_context",
            "artifactRef": "artifact://context/objective",
            "path": None,
        }
    ]


def test_describe_execution_preserves_target_semantics_for_alias_payloads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    record = _build_execution_record(state=MoonMindWorkflowState.FAILED)
    record.parameters = {
        "workflow": {
            "instructions": "Review aliased attachments.",
            "input_attachments": [
                {
                    "artifact_ref": "artifact://input/objective",
                    "filename": "objective.png",
                    "content_type": "image/png",
                }
            ],
            "steps": [
                {
                    "step_id": "inspect",
                    "title": "Inspect screenshot",
                    "input_attachments": [
                        {
                            "artifact_ref": "artifact://input/step",
                            "filename": "step.png",
                            "content_type": "image/png",
                        }
                    ],
                }
            ],
        },
        "target_diagnostics": {
            "targets": [
                {
                    "target_kind": "objective",
                    "refs": [
                        {
                            "ref_kind": "attachment_manifest",
                            "artifact_ref": "artifact://manifest/objective",
                        }
                    ],
                },
                {
                    "target_kind": "step",
                    "step_id": "inspect",
                    "refs": [
                        {
                            "ref_kind": "generated_context",
                            "artifact_ref": "artifact://context/step",
                        }
                    ],
                },
            ]
        },
    }
    mock_service.describe_execution.return_value = record
    app.dependency_overrides[_get_service] = lambda: mock_service
    _override_temporal_client(app)
    _override_user_dependencies(app, is_superuser=True)
    monkeypatch.setattr(settings.temporal_dashboard, "actions_enabled", True)
    monkeypatch.setattr(settings.temporal_dashboard, "temporal_workflow_editing_enabled", True)

    with TestClient(app) as test_client:
        response = test_client.get("/api/executions/mm:wf-1")

    assert response.status_code == 200
    targets = response.json()["targetDiagnostics"]["targets"]
    objective = next(target for target in targets if target["targetKind"] == "objective")
    step = next(target for target in targets if target["targetKind"] == "step")
    assert objective["attachments"][0]["artifactRef"] == "artifact://input/objective"
    assert objective["refs"][0]["artifactRef"] == "artifact://manifest/objective"
    assert step["stepId"] == "inspect"
    assert step["attachments"][0]["artifactRef"] == "artifact://input/step"
    assert step["refs"][0]["artifactRef"] == "artifact://context/step"


def test_describe_execution_omits_recovery_for_routine_recovery_action_gating(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    record = _build_execution_record(state=MoonMindWorkflowState.EXECUTING)
    record.parameters = {
        "workflow": {
            "instructions": "Review the screenshot.",
            "attachmentRefs": [
                {
                    "artifactRef": "artifact://input/objective-image",
                    "filename": "objective.png",
                    "contentType": "image/png",
                }
            ],
        }
    }
    mock_service.describe_execution.return_value = record
    app.dependency_overrides[_get_service] = lambda: mock_service
    _override_temporal_client(app)
    _override_user_dependencies(app, is_superuser=True)
    monkeypatch.setattr(settings.temporal_dashboard, "actions_enabled", True)
    monkeypatch.setattr(settings.temporal_dashboard, "temporal_workflow_editing_enabled", True)

    with TestClient(app) as test_client:
        response = test_client.get("/api/executions/mm:wf-1")

    assert response.status_code == 200
    body = response.json()
    assert body["retryFromStep"]["disabledReason"] == "state_not_eligible"
    assert body["targetDiagnostics"]["targets"][0]["targetKind"] == "objective"
    assert "recovery" not in body["targetDiagnostics"]


def test_mm773_serialize_execution_surfaces_comparison_source_related_run() -> None:
    record = _build_execution_record(state=MoonMindWorkflowState.COMPLETED)
    record.parameters = {
        "targetRuntime": "codex_cli",
        "model": "gpt-5.4",
        "workflow": {
            "runtime": {"mode": "codex_cli", "model": "gpt-5.4"},
            "comparison": {
                "kind": "model_runtime_comparison",
                "sourceWorkflowId": "mm:source-run",
                "sourceRunId": "run-source",
            },
        },
    }

    payload = _serialize_execution(record).model_dump(by_alias=True)

    assert payload["relatedRuns"] == [
        {
            "workflowId": "mm:source-run",
            "runId": "run-source",
            "relationship": "Comparison source",
            "status": None,
            "targetRuntime": None,
            "model": None,
            "requestedModel": None,
            "resolvedModel": None,
            "effort": None,
            "createdAt": None,
            "href": "/workflows/mm%3Asource-run?source=temporal",
        }
    ]


@pytest.mark.asyncio
async def test_mm773_hydrates_related_run_runtime_model_metadata() -> None:
    record = _build_execution_record(state=MoonMindWorkflowState.COMPLETED)
    record.parameters = {
        "workflow": {
            "comparison": {
                "kind": "model_runtime_comparison",
                "sourceWorkflowId": "mm:source-run",
                "sourceRunId": "run-source",
            },
        },
    }
    execution = _serialize_execution(record)
    source = _build_execution_record(state=MoonMindWorkflowState.COMPLETED)
    source.workflow_id = "mm:source-run"
    source.run_id = "run-source"
    source.close_status = TemporalExecutionCloseStatus.COMPLETED
    source.parameters = {
        "targetRuntime": "claude_code",
        "model": "gemini-2.5-pro",
        "requestedModel": "gemini-2.5-pro",
        "effort": "medium",
        "workflow": {"runtime": {"mode": "claude_code", "effort": "medium"}},
    }
    session = SimpleNamespace(get=AsyncMock(return_value=source))

    hydrated = await _hydrate_related_run_metadata(execution, session=session)
    related = hydrated.model_dump(by_alias=True)["relatedRuns"][0]

    assert related["workflowId"] == "mm:source-run"
    assert related["runId"] == "run-source"
    assert related["status"] == "completed"
    assert related["targetRuntime"] == "claude_code"
    assert related["model"] == "gemini-2.5-pro"
    assert related["requestedModel"] == "gemini-2.5-pro"
    assert related["effort"] == "medium"


@pytest.mark.asyncio
async def test_mm773_hydrates_related_run_metadata_for_same_owner() -> None:
    user = SimpleNamespace(id=uuid4(), is_superuser=False)
    record = _build_execution_record(owner_id=str(user.id))
    record.parameters = {
        "workflow": {
            "comparison": {
                "kind": "model_runtime_comparison",
                "sourceWorkflowId": "mm:source-run",
            },
        },
    }
    execution = _serialize_execution(record, user=user)
    source = _build_execution_record(
        state=MoonMindWorkflowState.COMPLETED,
        owner_id=str(user.id),
    )
    source.workflow_id = "mm:source-run"
    source.close_status = TemporalExecutionCloseStatus.COMPLETED
    source.parameters = {"targetRuntime": "codex_cli", "model": "gpt-5.4"}
    session = SimpleNamespace(get=AsyncMock(return_value=source))

    hydrated = await _hydrate_related_run_metadata(
        execution,
        session=session,
        user=user,
    )
    related = hydrated.model_dump(by_alias=True)["relatedRuns"][0]

    assert related["status"] == "completed"
    assert related["targetRuntime"] == "codex_cli"
    assert related["model"] == "gpt-5.4"


@pytest.mark.asyncio
async def test_mm773_hydrates_related_run_metadata_for_operator() -> None:
    # Single-user (#4351): related-run metadata hydrates for every instance
    # record; the admitted operator sees all linked runs without an owner
    # lookup.
    user = SimpleNamespace(id=uuid4(), is_superuser=False)
    record = _build_execution_record(owner_id=str(user.id))
    record.parameters = {
        "workflow": {
            "comparison": {
                "kind": "model_runtime_comparison",
                "sourceWorkflowId": "mm:source-run",
            },
        },
    }
    execution = _serialize_execution(record, user=user)
    source = _build_execution_record(
        state=MoonMindWorkflowState.COMPLETED,
        owner_id=str(uuid4()),
    )
    source.workflow_id = "mm:source-run"
    source.close_status = TemporalExecutionCloseStatus.COMPLETED
    source.parameters = {"targetRuntime": "codex_cli", "model": "gpt-5.4"}
    session = SimpleNamespace(get=AsyncMock(return_value=source))

    hydrated = await _hydrate_related_run_metadata(
        execution,
        session=session,
        user=user,
    )
    related = hydrated.model_dump(by_alias=True)["relatedRuns"][0]

    assert related["workflowId"] == "mm:source-run"
    assert related["status"] == "completed"
    assert related["targetRuntime"] == "codex_cli"
    assert related["model"] == "gpt-5.4"


def test_temporal_workflow_editing_actions_require_run_workflow_and_feature_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings.temporal_dashboard, "actions_enabled", True)
    monkeypatch.setattr(settings.temporal_dashboard, "temporal_workflow_editing_enabled", False)
    disabled_record = _build_execution_record(state=MoonMindWorkflowState.COMPLETED)

    disabled_actions = _serialize_execution(disabled_record).actions
    assert disabled_actions.can_edit_for_rerun is False
    assert (
        disabled_actions.disabled_reasons["canEditForRerun"]
        == "temporal_workflow_editing_disabled"
    )

    monkeypatch.setattr(settings.temporal_dashboard, "temporal_workflow_editing_enabled", True)
    non_user_record = _build_execution_record(
        workflow_type=TemporalWorkflowType.PROVIDER_PROFILE_MANAGER,
        state=MoonMindWorkflowState.COMPLETED,
    )

    non_user_actions = _serialize_execution(non_user_record).actions
    assert non_user_actions.can_edit_for_rerun is False
    assert (
        non_user_actions.disabled_reasons["canEditForRerun"]
        == "unsupported_workflow_type"
    )
    assert non_user_actions.can_rerun is False
    assert non_user_actions.disabled_reasons["canRerun"] == "unsupported_workflow_type"

    monkeypatch.setattr(settings.temporal_dashboard, "temporal_workflow_editing_enabled", False)
    disabled_non_user_actions = _serialize_execution(non_user_record).actions
    assert disabled_non_user_actions.can_rerun is False
    assert (
        disabled_non_user_actions.disabled_reasons["canRerun"]
        == "unsupported_workflow_type"
    )

def test_temporal_workflow_editing_actions_require_original_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings.temporal_dashboard, "actions_enabled", True)
    monkeypatch.setattr(settings.temporal_dashboard, "temporal_workflow_editing_enabled", True)
    record = _build_execution_record(
        state=MoonMindWorkflowState.COMPLETED,
        has_workflow_input_snapshot=False,
    )

    actions = _serialize_execution(record).actions

    assert actions.can_edit_for_rerun is False
    assert (
        actions.disabled_reasons["canEditForRerun"]
        == "original_task_input_snapshot_missing"
    )
    assert actions.can_rerun is False
    assert (
        actions.disabled_reasons["canRerun"]
        == "original_task_input_snapshot_missing"
    )


def test_mm644_failed_task_edit_for_rerun_requires_authoritative_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings.temporal_dashboard, "actions_enabled", True)
    monkeypatch.setattr(settings.temporal_dashboard, "temporal_workflow_editing_enabled", True)
    eligible = _build_execution_record(state=MoonMindWorkflowState.FAILED)

    eligible_body = _serialize_execution(eligible).model_dump(by_alias=True)

    assert eligible_body["taskInputSnapshot"]["available"] is True
    assert eligible_body["taskInputSnapshot"]["artifactRef"] == "art_snapshot_1"
    assert eligible_body["taskInputSnapshot"]["reconstructionMode"] == "authoritative"
    assert eligible_body["actions"]["canEditForRerun"] is True

    missing_snapshot = _build_execution_record(
        state=MoonMindWorkflowState.FAILED,
        has_workflow_input_snapshot=False,
    )
    missing_body = _serialize_execution(missing_snapshot).model_dump(by_alias=True)

    assert missing_body["taskInputSnapshot"]["available"] is False
    assert missing_body["actions"]["canEditForRerun"] is False
    assert (
        missing_body["actions"]["disabledReasons"]["canEditForRerun"]
        == "original_task_input_snapshot_missing"
    )


def test_workflow_gate_actions_expose_distinct_capabilities_and_consumed_refs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings.temporal_dashboard, "actions_enabled", True)
    monkeypatch.setattr(
        settings.temporal_dashboard, "temporal_workflow_editing_enabled", True
    )
    record = _build_execution_record(state=MoonMindWorkflowState.FAILED)
    record.finish_summary_json = {
        "controlStop": {
            "kind": "workflow_gate",
            "controlStopId": "verify:control-stop:6",
            "remainingWorkRef": "artifact://remaining/final",
            "workspaceHeadRef": "artifact://workspace/final",
            # A record written before #5340 may still claim admission; the
            # retired control-stop continuation is never offered for it.
            "metrics": {"remediationAdmitted": True},
            "auxiliaryOutcomes": {
                "gitPublication": {
                    "status": "failed",
                    "recoveryContract": {
                        "sourceWorkflowId": record.workflow_id,
                        "sourceRunId": record.run_id,
                        "sourceSemanticOutcome": "failed",
                        "target": {
                            "kind": "publication",
                            "publicationKind": "pull_request",
                            "sourcePublicationOperationId": "publish-1",
                            "semanticContext": "incomplete_draft_handoff",
                        },
                        "continuation": {
                            "phase": "resume_publication",
                            "publicationIdempotencyKey": (
                                publication_operation_key(
                                    source_workflow_id=record.workflow_id,
                                    source_run_id=record.run_id,
                                    publication_kind="pull_request",
                                    repository="MoonLadderStudios/MoonMind",
                                    head_ref="issue-3481",
                                    base_ref="main",
                                )
                            ),
                            "candidateRef": "artifact://workspace/final",
                            "beforePublicationCheckpointRef": (
                                "artifact://checkpoint/before-publication"
                            ),
                            "expectedHeadSha": "a" * 40,
                            "expectedTreeDigest": "sha256:" + "b" * 64,
                            "expectedDiffDigest": "sha256:" + "c" * 64,
                            "priorObservationsRef": "artifact://github/observations",
                            "secretScanRef": "artifact://scan/clean",
                            "diagnosticsRef": "artifact://diagnostics/publication",
                            "remainingWorkRef": "artifact://remaining/final",
                        },
                        "intent": {
                            "repository": "MoonLadderStudios/MoonMind",
                            "baseRef": "main",
                            "headRef": "issue-3481",
                            "mode": "draft_pr",
                            "branchPolicy": "reuse_exact_head",
                            "githubAuthorityRef": "managed-secret://github/source",
                        },
                        "candidateAccepted": False,
                        "hasPublishableChange": True,
                        "publicationAuthorityCurrent": True,
                        "incompleteDraftAuthorized": True,
                    },
                }
            },
        }
    }

    actions = _serialize_execution(record).actions.model_dump(by_alias=True)

    assert actions["canFullRetry"] is True
    assert actions["canRetryPublication"] is True
    assert actions["canRetryFromStep"] is True
    assert "canContinueRemediation" not in actions
    assert "canContinueRemediation" not in actions["disabledReasons"]
    consumed_refs = {
        "candidateRef": "artifact://workspace/final",
        "remainingWorkRef": "artifact://remaining/final",
    }
    assert actions["actionEvidence"]["editForRerun"] == consumed_refs
    assert actions["actionEvidence"]["fullRetry"] == consumed_refs
    assert "continueRemediation" not in actions["actionEvidence"]


def _publication_recovery_record() -> SimpleNamespace:
    record = _build_execution_record(
        state=MoonMindWorkflowState.FAILED, has_workflow_input_snapshot=False
    )
    operation_key = publication_operation_key(
        source_workflow_id=record.workflow_id,
        source_run_id=record.run_id,
        publication_kind="pull_request",
        repository="MoonLadderStudios/MoonMind",
        head_ref="issue-3481",
        base_ref="main",
    )
    record.finish_summary_json = {
        "controlStop": {
            "auxiliaryOutcomes": {
                "gitPublication": {
                    "status": "failed",
                    "recoveryContract": {
                        "sourceWorkflowId": record.workflow_id,
                        "sourceRunId": record.run_id,
                        "sourceSemanticOutcome": "accepted",
                        "target": {
                            "kind": "publication",
                            "publicationKind": "pull_request",
                            "sourcePublicationOperationId": "publish-1",
                            "semanticContext": "accepted",
                        },
                        "continuation": {
                            "phase": "resume_publication",
                            "publicationIdempotencyKey": operation_key,
                            "candidateRef": "artifact://candidate/accepted",
                            "verifiedRemoteCandidateRef": "artifact://remote/head",
                            "expectedHeadSha": "a" * 40,
                            "expectedTreeDigest": "sha256:" + "b" * 64,
                            "expectedDiffDigest": "sha256:" + "c" * 64,
                            "priorObservationsRef": "artifact://github/observations",
                            "secretScanRef": "artifact://scan/clean",
                            "diagnosticsRef": "artifact://diagnostics/publication",
                        },
                        "intent": {
                            "repository": "MoonLadderStudios/MoonMind",
                            "baseRef": "main",
                            "headRef": "issue-3481",
                            "mode": "pr",
                            "branchPolicy": "reuse_exact_head",
                            "githubAuthorityRef": "managed-secret://github/source",
                        },
                        "candidateAccepted": True,
                        "hasPublishableChange": True,
                        "publicationAuthorityCurrent": True,
                    },
                }
            }
        }
    }
    return record


def test_retry_publication_starts_stable_linked_workflow_and_deduplicates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = FastAPI()
    app.include_router(router)
    service = AsyncMock()
    record = _publication_recovery_record()
    service.describe_execution.return_value = record
    adapter = AsyncMock()
    contract_payload = record.finish_summary_json["controlStop"]["auxiliaryOutcomes"][
        "gitPublication"
    ]["recoveryContract"]
    from moonmind.workflows.temporal.publication_recovery import (
        PublicationRecoveryContract,
    )

    destination_id = publication_recovery_workflow_id(
        PublicationRecoveryContract.model_validate(contract_payload)
    )
    adapter.start_workflow.return_value = WorkflowStartResult(
        workflow_id=destination_id,
        run_id="publication-run-1",
    )
    app.dependency_overrides[_get_service] = lambda: service
    app.dependency_overrides[get_temporal_client_adapter] = lambda: adapter
    _override_user_dependencies(app, is_superuser=True)
    monkeypatch.setattr(settings.feature_flags, "publication_recovery_enabled", True)

    with TestClient(app) as test_client:
        first = test_client.post("/api/executions/mm:wf-1/retry-publication")
        duplicate = test_client.post("/api/executions/mm:wf-1/retry-publication")

    assert first.status_code == 201
    assert duplicate.status_code == 201
    assert first.json() == duplicate.json()
    assert first.json()["workflowId"] == destination_id
    assert "rolloutGeneration" not in first.json()
    assert adapter.start_workflow.await_count == 2
    for call_args in adapter.start_workflow.await_args_list:
        assert call_args.kwargs["workflow_id"] == destination_id
        assert call_args.kwargs["workflow_type"] == "MoonMind.PublicationRecoveryV1"
        # The recovery uses the source owner's credentials, not the operator's.
        assert call_args.kwargs["search_attributes"] == {
            "mm_owner_type": record.owner_type,
            "mm_owner_id": record.owner_id,
        }
        expected = PublicationRecoveryContract.model_validate(
            contract_payload
        ).model_dump(by_alias=True, mode="json")
        actual = dict(call_args.kwargs["input_args"])
        body = actual.pop("pullRequestBody")
        expected.pop("pullRequestBody")
        assert actual == expected
        assert "workflow mm:wf-1, run run-2" in body
        assert "Original task input was not retained" in body
        assert call_args.kwargs["memo"]["source_workflow_id"] == "mm:wf-1"
        assert call_args.kwargs["memo"]["publication_semantic_context"] == "accepted"
        assert "publication_recovery_generation" not in call_args.kwargs["memo"]
        assert call_args.kwargs["memo"][
            "publication_no_implementation_rerun"
        ] is True


def test_retry_publication_stops_before_temporal_when_rollout_disables_admission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = FastAPI()
    app.include_router(router)
    service = AsyncMock()
    service.describe_execution.return_value = _publication_recovery_record()
    adapter = AsyncMock()
    app.dependency_overrides[_get_service] = lambda: service
    app.dependency_overrides[get_temporal_client_adapter] = lambda: adapter
    _override_user_dependencies(app, is_superuser=True)
    monkeypatch.setattr(settings.feature_flags, "publication_recovery_enabled", False)

    with TestClient(app) as test_client:
        response = test_client.post("/api/executions/mm:wf-1/retry-publication")

    assert response.status_code == 409
    assert response.json()["detail"]["reason"] == "publication_recovery_disabled"
    adapter.start_workflow.assert_not_awaited()


_SAVED_WORK_SNAPSHOT = b"saved snapshot"
_SAVED_WORK_SNAPSHOT_DIGEST = hashlib.sha256(_SAVED_WORK_SNAPSHOT).hexdigest()
_SAVED_WORK_MANIFEST = json.dumps(
    {
        "schemaVersion": "saved-work-manifest/v1",
        "contentDigest": "sha256:" + _SAVED_WORK_SNAPSHOT_DIGEST,
        "outputs": [
            {
                "format": "full_snapshot",
                "status": "self_contained",
                "ref": "art_snapshot",
                "digest": "sha256:" + _SAVED_WORK_SNAPSHOT_DIGEST,
                "sizeBytes": len(_SAVED_WORK_SNAPSHOT),
            }
        ],
    }
).encode()


class _SavedWorkArtifacts:
    """Saved-work manifest metadata and bytes as the artifact service returns them."""

    def __init__(
        self,
        *,
        linked_workflow_id: str = "mm:wf-1",
        linked_run_id: str | None = "run-2",
        linked_namespace: str = "moonmind",
        content_type: str = "application/vnd.moonmind.saved-work-manifest+json;version=1",
    ) -> None:
        self.artifact = SimpleNamespace(
            artifact_id="art_saved",
            content_type=content_type,
            status=TemporalArtifactStatus.COMPLETE,
            sha256=hashlib.sha256(_SAVED_WORK_MANIFEST).hexdigest(),
            size_bytes=len(_SAVED_WORK_MANIFEST),
            metadata_json={},
            expires_at=None,
            deleted_at=None,
            hard_deleted_at=None,
            redaction_level=TemporalArtifactRedactionLevel.NONE,
        )
        self.snapshot = SimpleNamespace(
            artifact_id="art_snapshot",
            content_type="application/vnd.moonmind.worktree-archive",
            status=TemporalArtifactStatus.COMPLETE,
            sha256=_SAVED_WORK_SNAPSHOT_DIGEST,
            size_bytes=len(_SAVED_WORK_SNAPSHOT),
            metadata_json={},
            expires_at=None,
            deleted_at=None,
            hard_deleted_at=None,
            redaction_level=TemporalArtifactRedactionLevel.NONE,
        )
        self.links = [
            SimpleNamespace(
                namespace=linked_namespace,
                workflow_id=linked_workflow_id,
                run_id=linked_run_id,
            )
        ]
        self.accesses: list[ArtifactAccessContext] = []
        self.delegations: list[tuple[tuple[str, ...], str]] = []

    async def get_metadata(self, *, artifact_id: str, access: ArtifactAccessContext):
        assert artifact_id in {"art_saved", "art_snapshot"}
        self.accesses.append(ArtifactAccessContext.require(access))
        return (
            self.artifact if artifact_id == "art_saved" else self.snapshot,
            self.links if artifact_id == "art_saved" else [],
            False,
            SimpleNamespace(raw_access_allowed=True),
        )

    async def read(self, *, artifact_id: str, access: ArtifactAccessContext):
        # HTTP admission checks part metadata; it never extracts the snapshot.
        assert artifact_id == "art_saved"
        self.accesses.append(ArtifactAccessContext.require(access))
        return self.artifact, _SAVED_WORK_MANIFEST

    async def verified_dependencies(self, *, root_artifact_id, access):
        # This API boundary double represents an already sealed producer root.
        # Real closure integrity/retention is covered by artifact service tests.
        from moonmind.workflows.temporal.artifacts import (
            ArtifactDependency,
            ArtifactDependencyClosure,
            _dependency_digest,
        )

        assert root_artifact_id == self.artifact.artifact_id
        self.accesses.append(ArtifactAccessContext.require(access))
        dependencies = (
            ArtifactDependency(
                artifact_id=self.snapshot.artifact_id,
                sha256=_SAVED_WORK_SNAPSHOT_DIGEST,
                required=True,
                role="saved_work.output.full_snapshot",
            ),
        )
        return ArtifactDependencyClosure(
            dependencies=dependencies,
            unavailable_optional=(),
            sha256=_dependency_digest(self.artifact.sha256, dependencies),
        )

    async def delegate_read_access(self, *, artifact_ids, workflow_id, access):
        assert ArtifactAccessContext.require(access).is_operator
        self.delegations.append((tuple(artifact_ids), workflow_id))


def _lore_connection(projected_repository: str) -> Any:
    from moonmind.workflows.executions.repository_contract import RepositoryConnection

    return RepositoryConnection.model_validate(
        {
            "schemaVersion": "moonmind.repository-connection.v1",
            "id": "repository-connection:lore",
            "provider": "lore",
            "displayName": "Lore",
            "endpointRef": "lore://tactics",
            "allowedOperations": ["read", "write"],
            "clientPolicy": {
                "pinnedVersion": "1.0.0",
                "toolBundleRef": "tool-bundle:lore-1",
                "executableSha256": "sha256:lore",
            },
            "projection": {
                "provider": "github",
                "repository": projected_repository,
                "authority": "review_only",
                "statusSourceRef": "status:1",
            },
            "credential": {
                "source": "secret_ref",
                "credentialRef": {"provider": "managed", "key": "LORE_KEY"},
            },
            "lifecycle": "active",
            "ownership": {
                "ownerRef": "owner:ops",
                "scopeType": "system",
                "allowedPrincipalRefs": ["owner:ops"],
            },
            "hostingService": "lore",
        }
    )


def _repository_connections(*connections: Any):
    """The real repository-connection owner over a fresh in-memory database."""
    from sqlalchemy.pool import StaticPool

    from api_service.db.models import (
        Base,
        RepositoryConnectionAuditEvent,
        RepositoryConnectionRecord,
    )
    from api_service.services.repository_connections import RepositoryConnectionService

    async def dependency():
        engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
        async with engine.begin() as connection:
            await connection.run_sync(
                lambda sync: Base.metadata.create_all(
                    sync,
                    tables=[
                        RepositoryConnectionRecord.__table__,
                        RepositoryConnectionAuditEvent.__table__,
                    ],
                )
            )
        try:
            sessions = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
            async with sessions() as session:
                service = RepositoryConnectionService(session)
                for item in connections:
                    await service.create_connection(
                        item,
                        actor_ref="owner:ops",
                        request_id=f"seed:{item.id}",
                        principal_ref="owner:ops",
                        principal_scope=("system", None),
                    )
                yield lambda: service
        finally:
            await engine.dispose()

    return dependency


def _saved_work_app(monkeypatch, artifacts: _SavedWorkArtifacts, *connections: Any):
    app = FastAPI()
    app.include_router(router)
    service = AsyncMock()
    record = _build_execution_record(state=MoonMindWorkflowState.COMPLETED)
    service.describe_execution.return_value = record
    adapter = AsyncMock()
    app.dependency_overrides[_get_service] = lambda: service
    app.dependency_overrides[get_temporal_client_adapter] = lambda: adapter
    app.dependency_overrides[executions_module._get_saved_work_artifact_service] = (
        lambda: lambda: artifacts
    )
    app.dependency_overrides[
        executions_module._get_saved_work_repository_connections
    ] = _repository_connections(*connections)
    user = _override_user_dependencies(app, is_superuser=True)
    app.dependency_overrides[executions_module.get_artifact_access] = (
        lambda: access_for_test("operator")
    )
    monkeypatch.setattr(settings.feature_flags, "publication_recovery_enabled", True)
    return app, adapter, record, user


_SAVED_WORK_BODY = {
    "savedWorkRef": "art_saved",
    "destination": {
        "repository": "Dest/Repo",
        "objective": "pr",
        "baseBranch": "main",
        "headBranch": "saved/work",
        "strategy": "additive_import",
    },
}


@pytest.mark.parametrize("dependency", ["authority", "storage"])
@pytest.mark.parametrize(
    "boundary", ["construction", "manifest", "closure", "snapshot"]
)
def test_saved_work_publication_outage_does_not_start_replacement(
    monkeypatch, dependency, boundary
):
    from moonmind.workflows.temporal.artifacts import TemporalArtifactUnavailableError

    artifacts = _SavedWorkArtifacts()
    error = TemporalArtifactUnavailableError(
        "art_saved", dependency=dependency, operation="read"
    )
    if boundary == "manifest":
        artifacts.read = AsyncMock(side_effect=error)
    elif boundary == "closure":
        artifacts.verified_dependencies = AsyncMock(side_effect=error)
    elif boundary == "snapshot":
        metadata = artifacts.get_metadata

        async def part_metadata(**kwargs):
            if kwargs["artifact_id"] == "art_snapshot":
                raise error
            return await metadata(**kwargs)

        artifacts.get_metadata = part_metadata
    app, adapter, _record, _user = _saved_work_app(monkeypatch, artifacts)
    if boundary == "construction":

        def unavailable():
            raise error

        app.dependency_overrides[executions_module._get_saved_work_artifact_service] = (
            lambda: unavailable
        )
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.post(
            "/api/executions/mm:wf-1/retry-publication", json=_SAVED_WORK_BODY
        )
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == f"artifact_{dependency}_unavailable"
    assert artifacts.delegations == []
    adapter.start_workflow.assert_not_awaited()


def test_saved_work_publication_freezes_one_decision_without_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import hashlib

    artifacts = _SavedWorkArtifacts()
    app, adapter, record, user = _saved_work_app(monkeypatch, artifacts)
    adapter.start_workflow.side_effect = lambda **kwargs: WorkflowStartResult(
        workflow_id=kwargs["workflow_id"], run_id="publication-run"
    )

    with TestClient(app) as test_client:
        first = test_client.post(
            "/api/executions/mm:wf-1/retry-publication", json=_SAVED_WORK_BODY
        )
        duplicate = test_client.post(
            "/api/executions/mm:wf-1/retry-publication", json=_SAVED_WORK_BODY
        )

    assert first.status_code == 201, first.json()
    assert first.json() == duplicate.json()
    first_call, second_call = adapter.start_workflow.await_args_list
    assert first_call.kwargs == second_call.kwargs
    contract = first_call.kwargs["input_args"]
    assert first_call.kwargs["workflow_type"] == "MoonMind.PublicationRecoveryV1"
    assert first_call.kwargs["search_attributes"] == {
        "mm_owner_type": record.owner_type,
        "mm_owner_id": record.owner_id,
    }
    assert first_call.kwargs["workflow_id"].startswith(
        "mm:wf-1:saved-work-publication:"
    )
    assert contract["schemaVersion"] == "saved-work-publication-v1"
    assert contract["sourceRunId"] == record.run_id
    assert contract["savedWorkDigest"] == (
        "sha256:" + hashlib.sha256(_SAVED_WORK_MANIFEST).hexdigest()
    )
    assert contract["admittedPrincipal"] == str(user.id)
    assert contract["destination"]["expectedBaseSha"] is None
    # The immutable source creation time keeps a resubmitted candidate identical.
    assert datetime.fromisoformat(contract["commit"]["timestamp"]) == record.created_at
    assert contract["pullRequestTitle"] == "Publish saved work from mm:wf-1"
    assert first.json()["publicationIdempotencyKey"] == (
        contract["publicationIdempotencyKey"]
    )
    assert "token" not in json.dumps(contract).lower()
    assert first_call.kwargs["memo"]["publication_semantic_context"] == "saved_work"
    assert artifacts.accesses and all(
        access.is_operator for access in artifacts.accesses
    )
    assert (
        artifacts.delegations
        == [(("art_saved", "art_snapshot"), first_call.kwargs["workflow_id"])] * 2
    )


@pytest.mark.parametrize("source_run_id", [None, "run-2"])
@pytest.mark.parametrize("linked_run_id", [None, "run-stale"])
def test_saved_work_publication_requires_the_exact_source_run_link(
    monkeypatch: pytest.MonkeyPatch,
    source_run_id: str | None,
    linked_run_id: str | None,
) -> None:
    artifacts = _SavedWorkArtifacts(linked_run_id=linked_run_id)
    # Separate links matching each identity never establish the requested pair.
    artifacts.links.append(
        SimpleNamespace(namespace="moonmind", workflow_id="mm:other", run_id="run-2")
    )
    app, adapter, _record, _user = _saved_work_app(monkeypatch, artifacts)
    adapter.start_workflow.side_effect = lambda **kwargs: WorkflowStartResult(
        workflow_id=kwargs["workflow_id"], run_id="publication-run"
    )
    body = dict(_SAVED_WORK_BODY)
    if source_run_id is not None:
        body["sourceRunId"] = source_run_id

    with TestClient(app) as test_client:
        response = test_client.post(
            "/api/executions/mm:wf-1/retry-publication", json=body
        )

    assert response.status_code == 409, response.json()
    assert response.json()["detail"]["code"] == "saved_work_source_mismatch"
    adapter.start_workflow.assert_not_awaited()


def test_saved_work_publication_preserves_selected_run_after_workflow_advances(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    artifacts = _SavedWorkArtifacts(linked_run_id="run-selected")
    app, adapter, record, _user = _saved_work_app(monkeypatch, artifacts)
    adapter.start_workflow.side_effect = lambda **kwargs: WorkflowStartResult(
        workflow_id=kwargs["workflow_id"], run_id="publication-run"
    )
    body = {**_SAVED_WORK_BODY, "sourceRunId": "run-selected"}

    with TestClient(app) as test_client:
        first = test_client.post(
            "/api/executions/mm:wf-1/retry-publication", json=body
        )
        record.run_id = "run-next"
        duplicate = test_client.post(
            "/api/executions/mm:wf-1/retry-publication", json=body
        )

    assert first.status_code == 201, first.json()
    assert first.json() == duplicate.json()
    assert first.json()["sourceRunId"] == "run-selected"
    first_call, second_call = adapter.start_workflow.await_args_list
    assert first_call.kwargs == second_call.kwargs
    assert first_call.kwargs["input_args"]["sourceRunId"] == "run-selected"
    assert first_call.kwargs["memo"]["source_run_id"] == "run-selected"


@pytest.mark.parametrize(
    ("artifacts", "body", "status_code", "code"),
    [
        (
            _SavedWorkArtifacts(linked_workflow_id="mm:other"),
            _SAVED_WORK_BODY,
            409,
            "saved_work_source_mismatch",
        ),
        (
            _SavedWorkArtifacts(linked_namespace="foreign-namespace"),
            _SAVED_WORK_BODY,
            409,
            "saved_work_source_mismatch",
        ),
        (
            _SavedWorkArtifacts(content_type="application/json"),
            _SAVED_WORK_BODY,
            409,
            "saved_work_invalid",
        ),
        (
            _SavedWorkArtifacts(),
            {
                **_SAVED_WORK_BODY,
                "destination": {
                    **_SAVED_WORK_BODY["destination"],
                    "strategy": "empty_initialization",
                },
            },
            422,
            "saved_work_publication_invalid",
        ),
    ],
)
def test_saved_work_publication_rejects_foreign_or_unsupported_requests(
    monkeypatch: pytest.MonkeyPatch,
    artifacts: _SavedWorkArtifacts,
    body: dict[str, Any],
    status_code: int,
    code: str,
) -> None:
    app, adapter, _record, _user = _saved_work_app(monkeypatch, artifacts)

    with TestClient(app) as test_client:
        response = test_client.post(
            "/api/executions/mm:wf-1/retry-publication", json=body
        )

    assert response.status_code == status_code
    assert response.json()["detail"]["code"] == code
    adapter.start_workflow.assert_not_awaited()


@pytest.mark.parametrize(
    "projected",
    ["Dest/Repo", "https://github.com/dest/repo.git", "git@github.com:DEST/repo"],
)
def test_saved_work_publication_refuses_a_lore_review_projection(
    monkeypatch: pytest.MonkeyPatch, projected: str
) -> None:
    app, adapter, _record, _user = _saved_work_app(
        monkeypatch, _SavedWorkArtifacts(), _lore_connection(projected)
    )

    with TestClient(app) as test_client:
        response = test_client.post(
            "/api/executions/mm:wf-1/retry-publication", json=_SAVED_WORK_BODY
        )

    # No workflow starts, so nothing can push or open a PR on the projection.
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "publication_lore_authoritative"
    adapter.start_workflow.assert_not_awaited()


def test_saved_work_publication_to_an_unprojected_github_repository_is_admitted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, adapter, _record, _user = _saved_work_app(
        monkeypatch, _SavedWorkArtifacts(), _lore_connection("dest/other-repo")
    )
    adapter.start_workflow.side_effect = lambda **kwargs: WorkflowStartResult(
        workflow_id=kwargs["workflow_id"], run_id="publication-run"
    )

    with TestClient(app) as test_client:
        response = test_client.post(
            "/api/executions/mm:wf-1/retry-publication", json=_SAVED_WORK_BODY
        )

    assert response.status_code == 201, response.json()
    adapter.start_workflow.assert_awaited_once()


@pytest.mark.parametrize("objective", ["none", "auto"])
def test_saved_work_publication_admits_only_explicit_branch_or_pr_objectives(
    monkeypatch: pytest.MonkeyPatch, objective: str
) -> None:
    app, adapter, _record, _user = _saved_work_app(monkeypatch, _SavedWorkArtifacts())
    body = {
        **_SAVED_WORK_BODY,
        "destination": {**_SAVED_WORK_BODY["destination"], "objective": objective},
    }

    with TestClient(app) as test_client:
        response = test_client.post(
            "/api/executions/mm:wf-1/retry-publication", json=body
        )

    assert response.status_code == 422
    adapter.start_workflow.assert_not_awaited()


def test_saved_work_publication_uses_the_existing_rollout_admission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, adapter, _record, _user = _saved_work_app(monkeypatch, _SavedWorkArtifacts())
    monkeypatch.setattr(settings.feature_flags, "publication_recovery_enabled", False)

    with TestClient(app) as test_client:
        response = test_client.post(
            "/api/executions/mm:wf-1/retry-publication", json=_SAVED_WORK_BODY
        )

    assert response.status_code == 409
    assert response.json()["detail"]["reason"] == "publication_recovery_disabled"
    adapter.start_workflow.assert_not_awaited()


@pytest.mark.parametrize(
    ("flags", "submit_enabled", "reason"),
    [
        # An operator who turns publication recovery off keeps it off.
        (
            {"publication_recovery_enabled": False},
            True,
            "publication_recovery_disabled",
        ),
        (
            {"publication_recovery_allowed_modes": ""},
            True,
            "publication_mode_not_allowed",
        ),
        ({}, False, "temporal_submit_disabled"),
    ],
)
def test_saved_work_publication_availability_is_projected_from_the_policy(
    monkeypatch: pytest.MonkeyPatch,
    flags: dict[str, Any],
    submit_enabled: bool,
    reason: str,
) -> None:
    """MoonLadderStudios/MoonMind#4020: Workflow Detail reads publication
    availability from the execution's action projection, and the projection
    reports the same reason the publication-only route returns."""

    app, adapter, _record, _user = _saved_work_app(monkeypatch, _SavedWorkArtifacts())
    _override_temporal_client(app)
    monkeypatch.setattr(settings.temporal_dashboard, "actions_enabled", True)
    monkeypatch.setattr(settings.temporal_dashboard, "submit_enabled", submit_enabled)
    for name, value in flags.items():
        monkeypatch.setattr(settings.feature_flags, name, value)

    with TestClient(app) as test_client:
        detail = test_client.get("/api/executions/mm:wf-1")
        published = test_client.post(
            "/api/executions/mm:wf-1/retry-publication", json=_SAVED_WORK_BODY
        )

    assert detail.status_code == 200, detail.json()
    actions = detail.json()["actions"]
    assert actions["canPublishSavedWork"] is False
    assert actions["disabledReasons"]["canPublishSavedWork"] == reason
    assert "publishSavedWork" not in actions["actionEvidence"]
    # The server stays the final authority and refuses for the same reason.
    assert published.status_code in {409, 503}
    detail_body = published.json()["detail"]
    assert detail_body.get("reason", detail_body.get("code")) == reason
    adapter.start_workflow.assert_not_awaited()


def test_saved_work_publication_is_available_on_a_default_installation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MoonLadderStudios/MoonMind#4003: publication-only recovery of saved work
    works with shipped defaults, without a hidden rollout flag."""

    app, adapter, _record, _user = _saved_work_app(monkeypatch, _SavedWorkArtifacts())
    _override_temporal_client(app)
    adapter.start_workflow.side_effect = lambda **kwargs: WorkflowStartResult(
        workflow_id=kwargs["workflow_id"], run_id="publication-run"
    )
    # Shipped field defaults, independent of this process's environment.
    monkeypatch.setattr(
        settings, "temporal_dashboard", TemporalDashboardSettings.model_construct()
    )
    monkeypatch.setattr(
        settings, "feature_flags", FeatureFlagsSettings.model_construct()
    )

    with TestClient(app) as test_client:
        detail = test_client.get("/api/executions/mm:wf-1")
        published = test_client.post(
            "/api/executions/mm:wf-1/retry-publication", json=_SAVED_WORK_BODY
        )

    assert detail.status_code == 200, detail.json()
    actions = detail.json()["actions"]
    assert actions["canPublishSavedWork"] is True
    assert "canPublishSavedWork" not in actions["disabledReasons"]
    assert actions["actionEvidence"]["publishSavedWork"] == {
        "allowedModes": ["pr", "draft_pr", "branch"]
    }
    assert published.status_code == 201, published.json()
    adapter.start_workflow.assert_awaited_once()
    assert (
        "publication_recovery_generation"
        not in adapter.start_workflow.await_args.kwargs["memo"]
    )


def test_saved_work_publication_availability_survives_an_invalid_mode_setting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, adapter, _record, _user = _saved_work_app(monkeypatch, _SavedWorkArtifacts())
    _override_temporal_client(app)
    monkeypatch.setattr(settings.temporal_dashboard, "actions_enabled", True)
    monkeypatch.setattr(settings.temporal_dashboard, "submit_enabled", True)
    monkeypatch.setattr(
        settings.feature_flags, "publication_recovery_allowed_modes", "pr,auto"
    )

    with TestClient(app) as test_client:
        detail = test_client.get("/api/executions/mm:wf-1")

    # The execution stays readable; only saved-work publication is unavailable.
    assert detail.status_code == 200, detail.json()
    actions = detail.json()["actions"]
    assert actions["canPublishSavedWork"] is False
    assert (
        actions["disabledReasons"]["canPublishSavedWork"]
        == "publication_recovery_policy_invalid"
    )
    adapter.start_workflow.assert_not_awaited()


def test_saved_work_publication_availability_reports_destination_limits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, adapter, _record, _user = _saved_work_app(monkeypatch, _SavedWorkArtifacts())
    _override_temporal_client(app)
    adapter.start_workflow.side_effect = lambda **kwargs: WorkflowStartResult(
        workflow_id=kwargs["workflow_id"], run_id="publication-run"
    )
    monkeypatch.setattr(settings.temporal_dashboard, "actions_enabled", True)
    monkeypatch.setattr(settings.temporal_dashboard, "submit_enabled", True)
    monkeypatch.setattr(
        settings.feature_flags, "publication_recovery_allowed_modes", "pr,branch"
    )

    with TestClient(app) as test_client:
        actions = test_client.get("/api/executions/mm:wf-1").json()["actions"]
        admitted = test_client.post(
            "/api/executions/mm:wf-1/retry-publication", json=_SAVED_WORK_BODY
        )

    assert actions["canPublishSavedWork"] is True
    assert "canPublishSavedWork" not in actions["disabledReasons"]
    # The mode allowlist is the only destination limit; no repository or
    # owner cohort narrows it (#5340).
    assert actions["actionEvidence"]["publishSavedWork"] == {
        "allowedModes": ["pr", "branch"]
    }
    assert admitted.status_code == 201, admitted.json()


@pytest.mark.parametrize("malformed_field", ["metrics", "auxiliaryOutcomes"])
def test_workflow_gate_actions_ignore_malformed_optional_control_stop_fields(
    monkeypatch: pytest.MonkeyPatch,
    malformed_field: str,
) -> None:
    monkeypatch.setattr(settings.temporal_dashboard, "actions_enabled", True)
    record = _build_execution_record(state=MoonMindWorkflowState.FAILED)
    record.finish_summary_json = {
        "controlStop": {
            "kind": "workflow_gate",
            malformed_field: "not-an-object",
        }
    }

    actions = _serialize_execution(record).actions.model_dump(by_alias=True)

    assert actions["canFullRetry"] is True
    assert actions["canRetryPublication"] is False


def test_workflow_gate_actions_expose_action_specific_disabled_reasons(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings.temporal_dashboard, "actions_enabled", True)
    monkeypatch.setattr(
        settings.temporal_dashboard, "temporal_workflow_editing_enabled", True
    )
    record = _build_execution_record(state=MoonMindWorkflowState.FAILED)
    record.memo["finishSummary"] = {
        "controlStop": {
            "kind": "workflow_gate",
            "remainingWorkRef": "artifact://remaining/final",
            "workspaceHeadRef": "artifact://workspace/final",
            "metrics": {"remediationAdmitted": False},
            "auxiliaryOutcomes": {"gitPublication": {"status": "not_attempted"}},
        }
    }

    actions = _serialize_execution(record).actions.model_dump(by_alias=True)

    assert actions["canRetryPublication"] is False
    assert (
        actions["disabledReasons"]["canRetryPublication"]
        == "publication_not_failed"
    )
    assert actions["actionEvidence"]["fullRetry"] == {
        "candidateRef": "artifact://workspace/final",
        "remainingWorkRef": "artifact://remaining/final",
    }


def test_mm644_rerun_snapshot_payload_records_source_lineage() -> None:
    payload = _build_original_workflow_input_snapshot_payload(
        source_kind="rerun",
        payload={
            "repository": "MoonLadderStudios/MoonMind",
            "workflow": {
                "instructions": "MM-644 edited retry instructions.",
                "recovery": {
                    "kind": "edited_full_retry",
                    "sourceWorkflowId": "mm:failed-source",
                    "sourceRunId": "run-source",
                },
            },
        },
        task_payload={
            "instructions": "MM-644 edited retry instructions.",
            "recovery": {
                "kind": "edited_full_retry",
                "sourceWorkflowId": "mm:failed-source",
                "sourceRunId": "run-source",
            },
        },
        source_workflow_id="mm:failed-source",
        source_run_id="run-source",
    )

    assert payload["source"] == {
        "kind": "rerun",
        "sourceWorkflowId": "mm:failed-source",
        "sourceRunId": "run-source",
    }
    assert payload["draft"]["workflow"]["recovery"]["kind"] == "edited_full_retry"


@pytest.mark.asyncio
async def test_exact_rerun_reuses_source_task_input_snapshot_lineage() -> None:
    source = _build_execution_record(state=MoonMindWorkflowState.FAILED)
    source.memo = {
        **source.memo,
        "task_input_snapshot_ref": "artifact://snapshot/source",
        "task_input_snapshot_version": 1,
        "task_input_snapshot_source_kind": "create",
    }
    target = TemporalExecutionRecord(
        workflow_id="mm:rerun",
        run_id="run-rerun",
        namespace="moonmind",
        workflow_type=TemporalWorkflowType.USER_WORKFLOW,
        memo={},
        artifact_refs=[],
    )
    canonical = TemporalExecutionCanonicalRecord(
        workflow_id="mm:rerun",
        run_id="run-rerun",
        namespace="moonmind",
        workflow_type=TemporalWorkflowType.USER_WORKFLOW,
        memo={},
        artifact_refs=[],
    )
    session = _SnapshotReuseSession(canonical=canonical, projection=target)

    snapshot_ref = await _reuse_original_task_input_snapshot_from_source(
        session=session,
        source_record=source,
        target_record=target,
    )

    assert snapshot_ref == "artifact://snapshot/source"
    for record in (target, canonical):
        assert record.memo["task_input_snapshot_ref"] == "artifact://snapshot/source"
        assert record.memo["task_input_snapshot_version"] == 1
        assert record.memo["task_input_snapshot_source_kind"] == "rerun"
        assert record.artifact_refs == ["artifact://snapshot/source"]
    # Shared mutator adds locked canonical+projection fetches after the
    # caller's plain canonical lookup.
    assert session.get.await_count == 3
    session.get.assert_any_await(
        TemporalExecutionCanonicalRecord,
        "mm:rerun",
    )
    # Both rows exist, so the only new row is the artifact link they share.
    assert len(session.added) == 1
    link = session.added[0]
    assert isinstance(link, TemporalArtifactLink)
    assert link.artifact_id == "artifact://snapshot/source"
    assert link.namespace == "moonmind"
    assert link.workflow_id == "mm:rerun"
    assert link.run_id == "run-rerun"
    assert link.link_type == "input.original_snapshot"


@pytest.mark.asyncio
async def test_exact_rerun_reuses_snapshot_defaults_invalid_version() -> None:
    source = _build_execution_record(state=MoonMindWorkflowState.FAILED)
    source.memo = {
        **source.memo,
        "task_input_snapshot_ref": "artifact://snapshot/source",
        "task_input_snapshot_version": "2026-05-13T00:00:00Z",
        "task_input_snapshot_source_kind": "create",
    }
    target = TemporalExecutionCanonicalRecord(
        workflow_id="mm:rerun",
        run_id="run-rerun",
        namespace="moonmind",
        workflow_type=TemporalWorkflowType.USER_WORKFLOW,
        memo={},
        artifact_refs=[],
    )
    session = _SnapshotReuseSession(canonical=target)

    snapshot_ref = await _reuse_original_task_input_snapshot_from_source(
        session=session,
        source_record=source,
        target_record=target,
    )

    assert snapshot_ref == "artifact://snapshot/source"
    assert target.memo["task_input_snapshot_version"] == 1
    # The mutator repairs the missing projection from the canonical row.
    repaired, link = session.added
    assert isinstance(repaired, TemporalExecutionRecord)
    assert repaired.memo["task_input_snapshot_version"] == 1
    assert isinstance(link, TemporalArtifactLink)
    assert link.artifact_id == "artifact://snapshot/source"


def test_terminal_task_editing_actions_reject_parameter_fallback_without_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings.temporal_dashboard, "actions_enabled", True)
    monkeypatch.setattr(settings.temporal_dashboard, "temporal_workflow_editing_enabled", True)
    record = _build_execution_record(
        state=MoonMindWorkflowState.FAILED,
        has_workflow_input_snapshot=False,
    )
    record.parameters = {
        "requestType": "task",
        "repository": "Moon/Mind",
        "targetRuntime": "codex_cli",
        "workflow": {
            "instructions": "Run Jira Orchestrate for MM-501.",
            "steps": [
                {
                    "id": "step-1",
                    "title": "First step",
                    "instructions": "Do the first step.",
                }
            ],
        },
    }

    actions = _serialize_execution(record).actions

    assert actions.can_edit_for_rerun is False
    assert (
        actions.disabled_reasons["canEditForRerun"]
        == "original_task_input_snapshot_missing"
    )
    assert actions.can_rerun is False
    assert (
        actions.disabled_reasons["canEditForRerun"]
        == "original_task_input_snapshot_missing"
    )
    assert (
        actions.disabled_reasons["canRerun"]
        == "original_task_input_snapshot_missing"
    )


def test_terminal_task_editing_actions_reject_title_only_parameter_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings.temporal_dashboard, "actions_enabled", True)
    monkeypatch.setattr(settings.temporal_dashboard, "temporal_workflow_editing_enabled", True)
    record = _build_execution_record(
        state=MoonMindWorkflowState.FAILED,
        has_workflow_input_snapshot=False,
    )
    record.parameters = {
        "requestType": "task",
        "repository": "Moon/Mind",
        "targetRuntime": "codex_cli",
        "workflow": {
            "steps": [
                {
                    "id": "step-1",
                    "title": "Title without reconstructable instructions",
                }
            ],
        },
    }

    actions = _serialize_execution(record).actions

    assert actions.can_edit_for_rerun is False
    assert actions.can_rerun is False
    assert (
        actions.disabled_reasons["canEditForRerun"]
        == "original_task_input_snapshot_missing"
    )
    assert (
        actions.disabled_reasons["canRerun"]
        == "original_task_input_snapshot_missing"
    )


def test_describe_execution_disables_actions_when_feature_flag_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    mock_service.describe_execution.return_value = _build_execution_record()
    app.dependency_overrides[_get_service] = lambda: mock_service
    _override_temporal_client(app)
    _override_user_dependencies(app, is_superuser=True)
    monkeypatch.setattr(settings.temporal_dashboard, "actions_enabled", False)
    monkeypatch.setattr(settings.temporal_dashboard, "debug_fields_enabled", False)

    with TestClient(app) as test_client:
        response = test_client.get("/api/executions/mm:wf-1")

    assert response.status_code == 200
    body = response.json()
    assert body["actions"]["canPause"] is False
    assert body["actions"]["disabledReasons"]["pause"] == "actions_disabled"
    assert body["debugFields"] is None

def test_action_endpoints_reject_requests_when_actions_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = FastAPI()
    app.include_router(router)
    mock_service = AsyncMock()
    mock_service.describe_execution.return_value = _build_execution_record()
    app.dependency_overrides[_get_service] = lambda: mock_service
    _override_temporal_client(app)
    _override_user_dependencies(app, is_superuser=True)
    monkeypatch.setattr(settings.temporal_dashboard, "actions_enabled", False)

    with TestClient(app) as test_client:
        # Test update endpoint
        update_response = test_client.post(
            "/api/executions/mm:wf-1/update", json={"updateName": "RequestRerun"}
        )
        assert update_response.status_code == 403
        assert update_response.json()["detail"]["code"] == "actions_disabled"

        # Test signal endpoint
        signal_response = test_client.post(
            "/api/executions/mm:wf-1/signal", json={"signalName": "pause"}
        )
        assert signal_response.status_code == 403
        assert signal_response.json()["detail"]["code"] == "actions_disabled"

        # Test cancel endpoint
        cancel_response = test_client.post("/api/executions/mm:wf-1/cancel", json={})
        assert cancel_response.status_code == 403
        assert cancel_response.json()["detail"]["code"] == "actions_disabled"

def test_action_endpoints_allow_operator_and_validate_effects(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Single-user (#4351): the admitted operator reaches update/signal/
    # cancel on any instance record; state and approval validation still
    # apply at their owning boundaries (not asserted here).
    test_client, service, _user = client
    monkeypatch.setattr(settings.temporal_dashboard, "actions_enabled", True)
    service.describe_execution.return_value = _build_execution_record(
        owner_id="other-user"
    )
    service.describe_cancel_target_execution.return_value = _build_execution_record(
        owner_id="other-user"
    )
    service.update_execution.return_value = {
        "workflow_id": "mm:wf-1",
        "accepted": True,
        "applied": "immediate",
        "message": "ok",
    }
    service.signal_execution.return_value = _build_execution_record(
        owner_id="other-user"
    )
    service.cancel_execution.return_value = _build_execution_record(
        owner_id="other-user"
    )

    update_response = test_client.post(
        "/api/executions/mm:wf-1/update",
        json={"updateName": "SetTitle", "title": "Renamed by the operator"},
    )
    signal_response = test_client.post(
        "/api/executions/mm:wf-1/signal", json={"signalName": "pause"}
    )
    cancel_response = test_client.post("/api/executions/mm:wf-1/cancel", json={})

    for response in (update_response, signal_response, cancel_response):
        assert response.status_code != 404, response.json()

    service.update_execution.assert_awaited()
    service.signal_execution.assert_awaited()
    service.cancel_execution.assert_awaited()


def test_retired_continue_remediation_route_is_not_served(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # #5340 removed control-stop continuation: a stale client request is
    # rejected by routing and never reaches the execution service.
    test_client, service, _user = client
    monkeypatch.setattr(settings.temporal_dashboard, "actions_enabled", True)
    service.describe_execution.return_value = _build_execution_record(
        state=MoonMindWorkflowState.FAILED
    )

    response = test_client.post(
        "/api/executions/mm:wf-1/actions/continue-remediation", json={}
    )

    assert response.status_code in {404, 405}
    service.describe_execution.assert_not_awaited()


def test_serialize_execution_canceled_state_uses_correct_spelling() -> None:
    """Regression: 'cancelled' (British) must not leak into the Literal('canceled') field."""
    from api_service.db.models import TemporalExecutionCloseStatus

    record = SimpleNamespace(
        close_status=TemporalExecutionCloseStatus.CANCELED,
        search_attributes={"mm_entry": "run"},
        memo={},
        owner_id="user-1",
        entry="run",
        workflow_type=SimpleNamespace(value="MoonMind.UserWorkflow"),
        state=MoonMindWorkflowState.CANCELED,
        workflow_id="mm:canceled-1",
        namespace="moonmind",
        run_id="run-1",
        artifact_refs=[],
        created_at="2026-03-24T00:00:00Z",
        started_at="2026-03-24T00:00:00Z",
        updated_at="2026-03-24T00:00:00Z",
        closed_at="2026-03-24T00:00:00Z",
        integration_state=None,
    )

    payload = _serialize_execution(record)

    assert payload.status == "canceled"
    assert payload.dashboard_status == "canceled"
    assert payload.temporal_status == "canceled"


# --- native Workflow Chat binding API (MoonLadderStudios/MoonMind#3633) -------


_CHAT_BINDING_ALLOWED_KEYS = {
    "chatBindingId",
    "workflowId",
    "runId",
    "logicalStepId",
    "stepExecutionId",
    "chatUrl",
    "apiBase",
    "state",
    "readOnly",
    "capabilities",
    "unavailableReason",
}

# Identities that must never appear in the ordinary browser-safe response.
_CHAT_BINDING_FORBIDDEN_KEYS = {
    "providerSessionId",
    "bridgeSessionId",
    "agentRunId",
    "omnigentSessionId",
    "endpoint",
    "endpointRef",
    "omnigentEndpointRef",
    "hostId",
    "hostBindingRef",
    "runnerId",
    "omnigentRunnerRef",
    "credentialGeneration",
    "providerProfileId",
    "agentProfileSnapshotRef",
    "launchPolicyRef",
    "policyId",
    "workspace",
}


def _chat_binding_app(resolution=None, *, error=None, owner_id="user-123"):
    app = FastAPI()
    app.include_router(router)
    service = AsyncMock()
    service.describe_execution.return_value = _build_execution_record(owner_id=owner_id)
    app.dependency_overrides[_get_service] = lambda: service
    return app, service


class _FakeChatBindingStore:
    def __init__(self, resolution=None, error=None):
        self._resolution = resolution
        self._error = error

    async def resolve_chat_binding(
        self, *, workflow_id, run_id=None, preferred_run_id=None
    ):
        if self._error is not None:
            raise self._error
        return self._resolution


def _install_fake_store(monkeypatch, resolution=None, error=None):
    monkeypatch.setattr(
        executions_module,
        "OmnigentBridgeSessionStore",
        lambda *_a, **_k: _FakeChatBindingStore(resolution=resolution, error=error),
    )


def _use_default_latest_server_image(monkeypatch) -> None:
    """Serve as the default Compose deployment: a mutable ``latest`` image.

    The chat-binding projection publishes scoped navigation targets whenever
    native-UI serving is enabled; the server image identity is not a
    compatibility input, so no version pin or image digest is declared.
    """

    monkeypatch.delenv("OMNIGENT_NATIVE_UI_VERSION", raising=False)
    monkeypatch.delenv("OMNIGENT_NATIVE_UI_ENABLED", raising=False)
    monkeypatch.setenv(
        "OMNIGENT_IMAGE_REF", "ghcr.io/omnigent-ai/omnigent-server:latest"
    )


def test_chat_binding_prefers_the_authorized_current_run(monkeypatch) -> None:
    app, service = _chat_binding_app()
    _override_user_dependencies(app, is_superuser=True)
    current_run = service.describe_execution.return_value.run_id
    assert current_run
    observed = {}

    class RecordingStore:
        async def resolve_chat_binding(
            self, *, workflow_id, run_id=None, preferred_run_id=None
        ):
            observed.update(
                workflow_id=workflow_id,
                run_id=run_id,
                preferred_run_id=preferred_run_id,
            )
            return ChatBindingResolution(
                state="unavailable",
                read_only=True,
                chat_binding_id=None,
                workflow_id=workflow_id,
                run_id=current_run,
                step_execution_id=None,
                logical_step_id=None,
                capabilities={},
                unavailable_reason="no_session",
            )

    monkeypatch.setattr(
        executions_module,
        "OmnigentBridgeSessionStore",
        lambda *_a, **_k: RecordingStore(),
    )
    with TestClient(app) as client:
        response = client.get("/api/executions/mm:wf-1/chat-binding")

    assert response.status_code == 200
    assert observed["workflow_id"] == "mm:wf-1"
    assert observed["preferred_run_id"] == current_run


def test_chat_binding_available_is_browser_safe(monkeypatch) -> None:
    _use_default_latest_server_image(monkeypatch)
    resolution = ChatBindingResolution(
        state="available",
        read_only=False,
        chat_binding_id="chatb_opaque123",
        workflow_id="mm:wf-1",
        run_id="run-2",
        step_execution_id="mm:wf-1:run-2:implement:execution:1",
        logical_step_id="implement",
        capabilities={"viewTranscript": True, "sendMessage": True},
        unavailable_reason=None,
    )
    app, _service = _chat_binding_app()
    _override_user_dependencies(app, is_superuser=True)
    _install_fake_store(monkeypatch, resolution=resolution)

    with TestClient(app) as client:
        response = client.get("/api/executions/mm:wf-1/chat-binding")

    assert response.status_code == 200
    body = response.json()
    assert set(body.keys()) <= _CHAT_BINDING_ALLOWED_KEYS
    assert not (_CHAT_BINDING_FORBIDDEN_KEYS & set(body.keys()))
    assert body["chatBindingId"] == "chatb_opaque123"
    assert body["state"] == "available"
    assert body["readOnly"] is False
    # Server-generated, binding-scoped navigation targets.
    assert body["chatUrl"] == (
        "/omnigent-ui/workflow-chat/chatb_opaque123?embedded=1&sidebar=closed"
    )
    assert body["apiBase"] == "/api/workflow-chat-bindings/chatb_opaque123/omnigent"
    assert body["capabilities"] == {"viewTranscript": True, "sendMessage": True}


def test_chat_binding_terminal_is_read_only(monkeypatch) -> None:
    _use_default_latest_server_image(monkeypatch)
    resolution = ChatBindingResolution(
        state="ended",
        read_only=True,
        chat_binding_id="chatb_terminal",
        workflow_id="mm:wf-1",
        run_id="run-2",
        step_execution_id=None,
        logical_step_id=None,
        capabilities={"viewTranscript": True},
        unavailable_reason=None,
    )
    app, _service = _chat_binding_app()
    _override_user_dependencies(app, is_superuser=True)
    _install_fake_store(monkeypatch, resolution=resolution)

    with TestClient(app) as client:
        response = client.get("/api/executions/mm:wf-1/chat-binding")

    assert response.status_code == 200
    body = response.json()
    assert body["state"] == "ended"
    assert body["readOnly"] is True
    assert body["chatUrl"].startswith("/omnigent-ui/workflow-chat/chatb_terminal")


def test_chat_binding_unavailable_has_no_scoped_urls(monkeypatch) -> None:
    resolution = ChatBindingResolution(
        state="unavailable",
        read_only=True,
        chat_binding_id=None,
        workflow_id="mm:wf-1",
        run_id=None,
        step_execution_id=None,
        logical_step_id=None,
        capabilities={},
        unavailable_reason="no_session",
    )
    app, _service = _chat_binding_app()
    _override_user_dependencies(app, is_superuser=True)
    _install_fake_store(monkeypatch, resolution=resolution)

    with TestClient(app) as client:
        response = client.get("/api/executions/mm:wf-1/chat-binding")

    assert response.status_code == 200
    body = response.json()
    assert body["state"] == "unavailable"
    assert body["unavailableReason"] == "no_session"
    assert body["chatBindingId"] == ""
    assert body["chatUrl"] == ""
    assert body["apiBase"] == ""


def test_chat_binding_serving_disabled_falls_back(monkeypatch) -> None:
    # With native-UI serving disabled the scoped route fails closed to a 503, so
    # the binding projection must surface ``unavailable`` and drop ``chatUrl`` —
    # that selects the read-only compatibility fallback in the browser instead of
    # an iframe pointed at the router's 503 page (MoonMind#3638 requirement 7).
    monkeypatch.setenv("OMNIGENT_NATIVE_UI_ENABLED", "false")
    resolution = ChatBindingResolution(
        state="available",
        read_only=False,
        chat_binding_id="chatb_opaque123",
        workflow_id="mm:wf-1",
        run_id="run-2",
        step_execution_id=None,
        logical_step_id=None,
        capabilities={"viewTranscript": True, "sendMessage": True},
        unavailable_reason=None,
    )
    app, _service = _chat_binding_app()
    _override_user_dependencies(app, is_superuser=True)
    _install_fake_store(monkeypatch, resolution=resolution)

    with TestClient(app) as client:
        response = client.get("/api/executions/mm:wf-1/chat-binding")

    assert response.status_code == 200
    body = response.json()
    assert body["state"] == "unavailable"
    assert body["unavailableReason"] == "native_ui_serving_disabled"
    assert body["chatUrl"] == ""
    # The binding id itself is still returned; only the live surface is withheld.
    assert body["chatBindingId"] == "chatb_opaque123"


def test_chat_binding_bridge_disabled_falls_back(monkeypatch) -> None:
    # A bridge disabled in OMNIGENT_BRIDGE_CONFIG_PATH 404s the scoped route
    # before serving, so the projection must not advertise a live chatUrl.
    from api_service.api.routers import omnigent_bridge

    _use_default_latest_server_image(monkeypatch)
    monkeypatch.setattr(
        omnigent_bridge,
        "_BRIDGE_CONFIG",
        omnigent_bridge.get_bridge_config().model_copy(update={"enabled": False}),
    )
    resolution = ChatBindingResolution(
        state="available",
        read_only=False,
        chat_binding_id="chatb_opaque123",
        workflow_id="mm:wf-1",
        run_id="run-2",
        step_execution_id=None,
        logical_step_id=None,
        capabilities={"viewTranscript": True, "sendMessage": True},
        unavailable_reason=None,
    )
    app, _service = _chat_binding_app()
    _override_user_dependencies(app, is_superuser=True)
    _install_fake_store(monkeypatch, resolution=resolution)

    with TestClient(app) as client:
        response = client.get("/api/executions/mm:wf-1/chat-binding")

    assert response.status_code == 200
    body = response.json()
    assert body["state"] == "unavailable"
    assert body["unavailableReason"] == "omnigent_disabled"
    assert body["chatUrl"] == ""
    assert body["apiBase"] == ""


def test_chat_binding_ambiguous_returns_409(monkeypatch) -> None:
    app, _service = _chat_binding_app()
    _override_user_dependencies(app, is_superuser=True)
    _install_fake_store(monkeypatch, error=BridgeChatBindingAmbiguousError("ambiguous"))

    with TestClient(app) as client:
        response = client.get("/api/executions/mm:wf-1/chat-binding")

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "omnigent_chat_binding_ambiguous"


def test_chat_binding_resolves_for_operator_regardless_of_owner(monkeypatch) -> None:
    # Single-user (#4351): the admitted operator is authorized against any
    # instance workflow before binding resolution; recorded owner fields
    # are provenance, not gates. The response stays browser-safe.
    app, _service = _chat_binding_app(owner_id="another-user")
    _override_user_dependencies(app, is_superuser=False)
    resolution = ChatBindingResolution(
        state="available",
        read_only=True,
        chat_binding_id="",
        workflow_id="mm:wf-1",
        run_id="run-2",
        step_execution_id=None,
        logical_step_id=None,
        capabilities={},
        unavailable_reason=None,
    )
    _install_fake_store(monkeypatch, resolution=resolution)

    with TestClient(app) as client:
        response = client.get("/api/executions/mm:wf-1/chat-binding")

    assert response.status_code == 200
    body = response.json()
    assert set(body.keys()) <= _CHAT_BINDING_ALLOWED_KEYS
    assert not (_CHAT_BINDING_FORBIDDEN_KEYS & set(body.keys()))


def test_chat_binding_unknown_workflow_returns_404(monkeypatch) -> None:
    app = FastAPI()
    app.include_router(router)
    service = AsyncMock()
    service.describe_execution.side_effect = TemporalExecutionNotFoundError("missing")
    app.dependency_overrides[_get_service] = lambda: service
    _override_user_dependencies(app, is_superuser=True)
    _install_fake_store(monkeypatch, resolution=None)

    with TestClient(app) as client:
        response = client.get("/api/executions/mm:wf-unknown/chat-binding")

    assert response.status_code == 404


# ---------------------------------------------------------------------------
# MoonLadderStudios/MoonMind#3788 — Provider Profiles are runtime-owned launch
# contracts, so every launch-authoring path must reject a runtime/profile pair
# that the runtime-scoped selectors would never offer.
# ---------------------------------------------------------------------------


def _mm3788_provider_profile(
    *, profile_id: str, runtime_id: str
) -> SimpleNamespace:
    return SimpleNamespace(
        profile_id=profile_id,
        runtime_id=runtime_id,
        provider_id="minimax",
        default_model=None,
        default_effort=None,
        model_tiers=None,
        default_model_tier=None,
    )


def _mm3788_client(
    profile: SimpleNamespace, *, execute: Any = None
) -> Iterator[tuple[TestClient, AsyncMock]]:
    app = FastAPI()
    app.include_router(router)
    service = AsyncMock()
    service.create_execution.return_value = _build_execution_record()
    app.dependency_overrides[_get_service] = lambda: service

    class _Session:
        async def get(self, _model: object, profile_id: str) -> object | None:
            return profile if profile.profile_id == profile_id else None

        async def scalar(self, _stmt: object) -> object | None:
            # No Omnigent Agent Profile authority is seeded, so the Omnigent
            # selection service is the one that rejects an Omnigent submission.
            if _stmt.column_descriptions[0].get("entity") is ManagedAgentProviderProfile:
                return profile
            return None

        async def execute(self, _stmt):
            if execute is not None:
                return await execute(_stmt)
            return SimpleNamespace(all=lambda: [])

    app.dependency_overrides[get_async_session] = lambda: _Session()
    _override_temporal_client(app)
    _override_user_dependencies(app, is_superuser=True)

    with TestClient(app) as test_client:
        yield test_client, service

    app.dependency_overrides.clear()


def _mm3788_task_request(*, target_runtime: str, profile_id: str) -> dict[str, Any]:
    return {
        "type": "workflow",
        "payload": {
            "targetRuntime": target_runtime,
            "workflow": {
                "title": "MM-3788 runtime scoped launch",
                "instructions": "Launch with an explicit provider profile.",
                "runtime": {
                    "mode": target_runtime,
                    "providerProfileRef": profile_id,
                },
            },
        },
    }


def test_mm3788_create_execution_rejects_provider_profile_from_another_runtime() -> None:
    profile = _mm3788_provider_profile(
        profile_id="codex_minimax_team", runtime_id="codex_cli"
    )

    for test_client, service in _mm3788_client(profile):
        response = test_client.post(
            "/api/executions",
            json=_mm3788_task_request(
                target_runtime="claude_code", profile_id="codex_minimax_team"
            ),
        )

    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["code"] == "provider_profile_runtime_mismatch"
    # The response must identify both sides of the incompatible pair.
    assert detail["profileId"] == "codex_minimax_team"
    assert detail["profileRuntime"] == "codex_cli"
    assert detail["selectedRuntime"] == "claude_code"
    assert "codex_minimax_team" in detail["message"]
    assert "claude_code" in detail["message"]
    # The check runs before the launch is created.
    service.create_execution.assert_not_awaited()


def test_mm3788_create_execution_accepts_provider_profile_owned_by_selected_runtime() -> None:
    profile = _mm3788_provider_profile(
        profile_id="claude_minimax_team", runtime_id="claude_code"
    )

    for test_client, service in _mm3788_client(profile):
        response = test_client.post(
            "/api/executions",
            json=_mm3788_task_request(
                target_runtime="claude_code", profile_id="claude_minimax_team"
            ),
        )

    assert response.status_code == 201
    initial_parameters = service.create_execution.await_args.kwargs[
        "initial_parameters"
    ]
    assert initial_parameters["targetRuntime"] == "claude_code"
    assert initial_parameters["profileId"] == "claude_minimax_team"


@pytest.mark.parametrize(
    "runtime,provider_id,model,effort",
    [
        ("claude_code", "anthropic", "claude-opus-5", "xhigh"),
        ("codex_cli", "openai", "gpt-5", "xhigh"),
    ],
)
@pytest.mark.parametrize("selection", ["profile_inferred", "omitted", "explicit"])
def test_profile_selected_runtime_survives_deployment_default(
    monkeypatch, runtime, provider_id, model, effort, selection
) -> None:
    """Replay the UI's untouched advanced-runtime control at Temporal admission."""
    monkeypatch.setattr(settings.workflow, "default_runtime", "omnigent")
    profile = _mm3788_provider_profile(profile_id="subscription", runtime_id=runtime)
    profile.provider_id = provider_id
    body = _mm3788_task_request(target_runtime=runtime, profile_id=profile.profile_id)
    authored = body["payload"]["workflow"]["runtime"]
    authored.update(model=model, effort=effort)
    if selection == "profile_inferred":
        authored["authored"] = False
    elif selection == "omitted":
        del body["payload"]["targetRuntime"]
        del authored["mode"]

    for test_client, service in _mm3788_client(profile):
        response = test_client.post("/api/executions", json=body)

    assert response.status_code == 201, response.text
    parameters = service.create_execution.await_args.kwargs["initial_parameters"]
    assert parameters["targetRuntime"] == runtime
    assert parameters["profileId"] == profile.profile_id
    assert parameters["model"] == model
    assert parameters["effort"] == effort
    assert parameters["workflow"]["runtime"]["mode"] == runtime


@pytest.mark.parametrize("explicit_omnigent", [False, True])
def test_profile_runtime_inference_does_not_bypass_omnigent_authority(
    monkeypatch, explicit_omnigent
) -> None:
    monkeypatch.setattr(settings.workflow, "default_runtime", "claude_code")
    profile = _mm3788_provider_profile(
        profile_id="subscription", runtime_id="claude_code"
    )
    profile.execution_configuration = {
        "profileId": "missing", "version": 1, "digest": "sha256:" + "a" * 64,
    }
    body = _mm3788_task_request(
        target_runtime="omnigent" if explicit_omnigent else "claude_code",
        profile_id=profile.profile_id,
    )
    body["payload"]["workflow"]["runtime"]["authored"] = explicit_omnigent
    for test_client, service in _mm3788_client(profile):
        response = test_client.post("/api/executions", json=body)

    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "profile_execution_configuration_required"
    service.create_execution.assert_not_awaited()


def test_mm3788_create_execution_rejects_legacy_runtime_alias_mismatch() -> None:
    """Canonical runtime IDs decide the comparison, not the submitted spelling."""

    profile = _mm3788_provider_profile(
        profile_id="claude_minimax_team", runtime_id="claude_code"
    )

    for test_client, _service in _mm3788_client(profile):
        response = test_client.post(
            "/api/executions",
            json=_mm3788_task_request(
                target_runtime="codex", profile_id="claude_minimax_team"
            ),
        )

    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["selectedRuntime"] == "codex_cli"
    assert detail["profileRuntime"] == "claude_code"


def test_mm3788_create_execution_leaves_omnigent_compatibility_to_the_selection_service() -> None:
    """`omnigent` is a facade: the profile stays owned by the managed runtime.

    Runtime ownership is therefore not compared here; Omnigent compatibility is
    enforced against the selected execution target by
    ``omnigent_agent_profile_selection``.
    """

    profile = _mm3788_provider_profile(
        profile_id="codex_minimax_team", runtime_id="codex_cli"
    )

    for test_client, service in _mm3788_client(profile):
        response = test_client.post(
            "/api/executions",
            json=_mm3788_task_request(
                target_runtime="omnigent", profile_id="codex_minimax_team"
            ),
        )

    # A `codex_cli` profile under `runtime_id != omnigent` is never a runtime
    # mismatch: the submission proceeds into the Omnigent selection service,
    # which owns compatibility against the selected execution target.
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "profile_execution_configuration_required"
    service.create_execution.assert_not_awaited()


def test_mm3788_runtime_ownership_check_skips_the_omnigent_facade() -> None:
    profile = _mm3788_provider_profile(
        profile_id="codex_minimax_team", runtime_id="codex_cli"
    )

    executions_module._require_provider_profile_runtime(
        profile=profile,
        profile_id=profile.profile_id,
        selected_runtime="omnigent",
    )


def test_mm3788_runtime_ownership_check_skips_an_unspecified_runtime() -> None:
    """With no effective runtime in the request there is nothing to compare."""

    profile = _mm3788_provider_profile(
        profile_id="codex_minimax_team", runtime_id="codex_cli"
    )

    executions_module._require_provider_profile_runtime(
        profile=profile,
        profile_id=profile.profile_id,
        selected_runtime=None,
    )


@pytest.mark.asyncio
async def test_mm3788_recurring_runtime_metadata_rejects_cross_runtime_profile() -> None:
    profile = _mm3788_provider_profile(
        profile_id="codex_minimax_team", runtime_id="codex_cli"
    )
    session = SimpleNamespace(get=AsyncMock(return_value=profile))

    with pytest.raises(HTTPException) as exc_info:
        await _resolve_recurring_runtime_metadata(
            {
                "workflowType": "MoonMind.UserWorkflow",
                "initialParameters": {
                    "targetRuntime": "claude_code",
                    "workflow": {
                        "runtime": {
                            "mode": "claude_code",
                            "providerProfileRef": "codex_minimax_team",
                        }
                    },
                },
            },
            session=session,
        )

    assert exc_info.value.status_code == 409
    assert exc_info.value.detail["code"] == "provider_profile_runtime_mismatch"
    assert exc_info.value.detail["profileRuntime"] == "codex_cli"
    assert exc_info.value.detail["selectedRuntime"] == "claude_code"


@pytest.mark.asyncio
async def test_mm3788_recurring_runtime_metadata_accepts_owned_profile() -> None:
    profile = _mm3788_provider_profile(
        profile_id="claude_minimax_team", runtime_id="claude_code"
    )
    session = _ProfileRouteSession(profile)

    metadata = await _resolve_recurring_runtime_metadata(
        {
            "workflowType": "MoonMind.UserWorkflow",
            "initialParameters": {
                "targetRuntime": "claude_code",
                "workflow": {
                    "runtime": {
                        "mode": "claude_code",
                        "providerProfileRef": "claude_minimax_team",
                    }
                },
            },
        },
        session=session,
    )

    assert metadata["targetRuntime"] == "claude_code"
    assert metadata["profileId"] == "claude_minimax_team"


class _ProfileRouteSession:
    """Session holding one Provider Profile and no Omnigent configuration."""

    def __init__(self, profile: SimpleNamespace) -> None:
        self._profile = profile
        self.commit = AsyncMock()
        self.refresh = AsyncMock()

    async def get(self, _model: object, profile_id: str) -> object | None:
        return self._profile if self._profile.profile_id == profile_id else None

    async def execute(self, statement: Any) -> _ExecuteResult:
        if statement.column_descriptions[0].get("entity") is ManagedAgentProviderProfile:
            runtime = statement.compile().params.get("runtime_id_1")
            if runtime == self._profile.runtime_id:
                return _ExecuteResult([self._profile])
        return _ExecuteResult([])


def _mm3833_recurring_request(runtime: dict[str, Any]) -> dict[str, Any]:
    return {
        "workflowType": "MoonMind.UserWorkflow",
        "initialParameters": {"workflow": {"runtime": runtime}},
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "runtime",
    [
        {"providerProfileRef": "subscription"},
        # The form's untouched advanced control is not an authored runtime.
        {
            "mode": "omnigent",
            "authored": False,
            "providerProfileRef": "subscription",
        },
    ],
    ids=["omitted", "untouched_control"],
)
async def test_mm3833_recurring_schedule_follows_the_profile_route_like_create(
    monkeypatch, runtime
) -> None:
    """A schedule pinned to a direct Profile resolves the runtime Create does."""

    monkeypatch.setattr(settings.workflow, "default_runtime", "omnigent")
    profile = _mm3788_provider_profile(
        profile_id="subscription", runtime_id="codex_cli"
    )

    metadata = await _resolve_recurring_runtime_metadata(
        _mm3833_recurring_request(dict(runtime)),
        session=_ProfileRouteSession(profile),
    )

    assert metadata["targetRuntime"] == "codex_cli"
    assert metadata["profileId"] == "subscription"
    assert metadata["runtimeCutover"]["selectionSource"] == "profile"


@pytest.mark.asyncio
async def test_mm3833_recurring_schedule_keeps_explicit_runtime_and_custom_model(
    monkeypatch,
) -> None:
    monkeypatch.setattr(settings.workflow, "default_runtime", "omnigent")
    profile = _mm3788_provider_profile(
        profile_id="claude_team", runtime_id="claude_code"
    )

    metadata = await _resolve_recurring_runtime_metadata(
        _mm3833_recurring_request(
            {
                "mode": "claude_code",
                "providerProfileRef": "claude_team",
                "model": "claude-custom-model",
                "effort": "high",
            }
        ),
        session=_ProfileRouteSession(profile),
    )

    assert metadata["targetRuntime"] == "claude_code"
    assert metadata["runtimeCutover"]["selectionSource"] == "authored"
    assert metadata["model"] == "claude-custom-model"
    assert metadata["requestedModel"] == "claude-custom-model"
    assert metadata["effort"] == "high"


@pytest.mark.asyncio
async def test_mm3833_recurring_schedule_rejects_a_forged_untouched_pair() -> None:
    """A forged explicit runtime is still checked when the Profile is loaded first."""

    profile = _mm3788_provider_profile(
        profile_id="codex_minimax_team", runtime_id="codex_cli"
    )

    with pytest.raises(HTTPException) as exc_info:
        await _resolve_recurring_runtime_metadata(
            _mm3833_recurring_request(
                {"mode": "claude_code", "providerProfileRef": "codex_minimax_team"}
            ),
            session=_ProfileRouteSession(profile),
        )

    assert exc_info.value.status_code == 409
    assert exc_info.value.detail["code"] == "provider_profile_runtime_mismatch"


def test_mm3833_create_records_the_profile_route_as_non_authored(
    monkeypatch,
) -> None:
    monkeypatch.setattr(settings.workflow, "default_runtime", "omnigent")
    profile = _mm3788_provider_profile(
        profile_id="subscription", runtime_id="codex_cli"
    )
    body = _mm3788_task_request(target_runtime="codex_cli", profile_id="subscription")
    del body["payload"]["targetRuntime"]
    del body["payload"]["workflow"]["runtime"]["mode"]

    for test_client, service in _mm3788_client(profile):
        response = test_client.post("/api/executions", json=body)

    assert response.status_code == 201, response.text
    parameters = service.create_execution.await_args.kwargs["initial_parameters"]
    assert parameters["targetRuntime"] == "codex_cli"
    assert parameters["runtimeCutover"]["selectionSource"] == "profile"


def test_mm3833_cli_profile_pin_selects_the_create_route(monkeypatch) -> None:
    """`moonmind workflow run --provider-profile` resolves like the form."""

    from moonmind.workflow_cli import build_execution_payload

    monkeypatch.setattr(settings.workflow, "default_runtime", "omnigent")
    profile = _mm3788_provider_profile(
        profile_id="subscription", runtime_id="codex_cli"
    )
    profile.default_model = "gpt-profile-default"

    for test_client, service in _mm3788_client(profile):
        response = test_client.post(
            "/api/executions",
            json=build_execution_payload(
                instructions="Run with the pinned Profile.",
                provider_profile="subscription",
                idempotency_key="mm3833-cli-profile",
            ),
        )

    assert response.status_code == 201, response.text
    parameters = service.create_execution.await_args.kwargs["initial_parameters"]
    assert parameters["targetRuntime"] == "codex_cli"
    assert parameters["profileId"] == "subscription"
    assert parameters["model"] == "gpt-profile-default"
    assert parameters["runtimeCutover"]["selectionSource"] == "profile"


@pytest.mark.parametrize("entrypoint", ["api", "cli", "recurring"])
def test_saved_profile_default_selects_create_route_and_model(
    monkeypatch, settings_overrides, entrypoint
) -> None:
    from api_service.db.models import SettingsOverride
    from moonmind.workflow_cli import build_execution_payload

    monkeypatch.setattr(settings.workflow, "default_runtime", "omnigent")
    profile = ManagedAgentProviderProfile(
        profile_id="saved-subscription",
        runtime_id="codex_cli",
        provider_id="openai",
        enabled=True,
        is_default=False,
        default_model="gpt-saved-default",
        default_model_tier=1,
        model_tiers=[],
        secret_refs={},
        max_parallel_runs=1,
        cooldown_after_429_seconds=0,
    )
    saved_default = SettingsOverride(
        key="workflow.default_provider_profile_ref",
        value_json=profile.profile_id,
        value_version=1,
    )

    settings_overrides[saved_default.key] = saved_default

    async def execute(statement):
        entity = statement.column_descriptions[0].get("entity")
        rows = [profile] if entity is ManagedAgentProviderProfile else []
        return SimpleNamespace(
            all=lambda: rows,
            scalars=lambda: SimpleNamespace(all=lambda: rows),
        )

    body = (
        build_execution_payload(instructions="Use the saved default Profile.")
        if entrypoint == "cli"
        else {
            "type": "workflow",
            "payload": {"workflow": {"instructions": "Use the saved default Profile."}},
        }
    )
    create_definition = AsyncMock(
        return_value=SimpleNamespace(
            id=uuid4(),
            name="Saved default",
            cron="0 * * * *",
            timezone="UTC",
            next_run_at=datetime.now(UTC) + timedelta(hours=1),
        )
    )
    if entrypoint == "recurring":
        body["payload"]["schedule"] = {"mode": "recurring", "cron": "0 * * * *"}
        monkeypatch.setattr(
            "api_service.services.recurring_workflows_service.RecurringWorkflowsService.create_definition",
            create_definition,
        )
    for test_client, service in _mm3788_client(profile, execute=execute):
        response = test_client.post("/api/executions", json=body)

    assert response.status_code == 201, response.text
    if entrypoint == "recurring":
        parameters = create_definition.await_args.kwargs["target"]["initialParameters"]
        assert (
            parameters["workflow"]["runtime"]["providerProfileRef"]
            == profile.profile_id
        )
        service.create_execution.assert_not_awaited()
    else:
        parameters = service.create_execution.await_args.kwargs["initial_parameters"]
    assert parameters["targetRuntime"] == "codex_cli"
    assert parameters["profileId"] == "saved-subscription"
    assert parameters["model"] == "gpt-saved-default"
    assert parameters["runtimeCutover"]["selectionSource"] == "profile"


@pytest.mark.parametrize("entrypoint", ["api", "recurring"])
@pytest.mark.parametrize(
    "selector",
    [{"providerId": "minimax", "tagsAll": ["team"]}, {}],
    ids=["explicit-pool", "empty-selector"],
)
def test_saved_profile_default_preserves_explicit_profile_selector(
    monkeypatch, entrypoint, selector
) -> None:
    default_ref = AsyncMock(
        return_value=WorkflowCreationDefaults("codex_cli", "saved-openai")
    )
    monkeypatch.setattr(
        "api_service.services.settings_catalog.SettingsCatalogService.workflow_creation_defaults",
        default_ref,
    )
    profile = _mm3788_provider_profile(
        profile_id="saved-openai", runtime_id="codex_cli"
    )
    profile.provider_id = "openai"
    body = {
        "type": "workflow",
        "payload": {
            "workflow": {
                "instructions": "Choose an available account from the requested pool.",
                "runtime": {"mode": "codex_cli", "profileSelector": selector},
            }
        },
    }
    create_definition = AsyncMock(
        return_value=SimpleNamespace(
            id=uuid4(),
            name="Selector",
            cron="0 * * * *",
            timezone="UTC",
            next_run_at=datetime.now(UTC) + timedelta(hours=1),
        )
    )
    if entrypoint == "recurring":
        body["payload"]["schedule"] = {"mode": "recurring", "cron": "0 * * * *"}
        monkeypatch.setattr(
            "api_service.services.recurring_workflows_service.RecurringWorkflowsService.create_definition",
            create_definition,
        )
    for test_client, service in _mm3788_client(profile):
        response = test_client.post("/api/executions", json=body)

    assert response.status_code == 201, response.text
    parameters = (
        create_definition.await_args.kwargs["target"]["initialParameters"]
        if entrypoint == "recurring"
        else service.create_execution.await_args.kwargs["initial_parameters"]
    )
    expected_profile = None if selector else profile.profile_id
    assert parameters.get("profileId") == expected_profile
    runtime = parameters["workflow"]["runtime"]
    assert runtime.get("providerProfileRef") == expected_profile
    assert runtime["profileSelector"] == selector
    default_ref.assert_awaited_once()


def test_saved_profile_default_does_not_replace_explicit_profile(monkeypatch) -> None:
    from moonmind.workflow_cli import build_execution_payload

    default_ref = AsyncMock(
        return_value=WorkflowCreationDefaults("codex_cli", "another-account")
    )
    monkeypatch.setattr(
        "api_service.services.settings_catalog.SettingsCatalogService.workflow_creation_defaults",
        default_ref,
    )
    profile = _mm3788_provider_profile(
        profile_id="pinned-account", runtime_id="codex_cli"
    )
    for test_client, service in _mm3788_client(profile):
        response = test_client.post(
            "/api/executions",
            json=build_execution_payload(
                instructions="Keep my chosen account.",
                provider_profile=profile.profile_id,
            ),
        )

    assert response.status_code == 201, response.text
    assert (
        service.create_execution.await_args.kwargs["initial_parameters"]["profileId"]
        == profile.profile_id
    )
    default_ref.assert_awaited_once()


def test_saved_profile_default_does_not_replace_agent_profile_account(
    client, monkeypatch
) -> None:
    from moonmind.workflow_cli import build_execution_payload

    default_ref = AsyncMock(
        return_value=WorkflowCreationDefaults("codex_cli", "another-account")
    )
    monkeypatch.setattr(
        "api_service.services.settings_catalog.SettingsCatalogService.workflow_creation_defaults",
        default_ref,
    )
    body = build_execution_payload(
        instructions="Keep the Agent Profile account.",
        agent_profile="team-codex",
        provider_profile="oauth-team",
    )
    # The account is pinned only inside the explicit Agent Profile selection.
    body["payload"]["task"].pop("providerProfileRef")
    test_client, service, _user = client
    response, compile_plan, _binding = _mm3935_post_through_plan_owner(
        test_client, service, body, db_session=_Mm3833AgentProfileAdmissionSession()
    )

    assert response.status_code == 201, response.text
    compile_plan.assert_awaited_once()
    parameters = service.create_execution.await_args.kwargs["initial_parameters"]
    assert parameters["agentProfileSnapshot"]["providerProfileRef"] == "oauth-team"
    default_ref.assert_awaited_once()


def test_saved_profile_default_is_fixed_before_preset_expansion(monkeypatch) -> None:
    from moonmind.workflows.executions.preset_goal_scheduler import GoalPresetSchedule

    default_ref = AsyncMock(
        side_effect=[
            WorkflowCreationDefaults("omnigent", "subscription"),
            WorkflowCreationDefaults("omnigent", "different-account"),
        ]
    )
    monkeypatch.setattr(
        "api_service.services.settings_catalog.SettingsCatalogService.workflow_creation_defaults",
        default_ref,
    )
    monkeypatch.setattr(settings.workflow, "default_runtime", "omnigent")
    profile = _mm3788_provider_profile(
        profile_id="subscription", runtime_id="codex_cli"
    )
    captured = {}

    class Catalog:
        def __init__(self, session):
            pass

        async def expand_template(self, **kwargs):
            captured.update(kwargs)
            return {"steps": [{"id": "step-1", "instructions": "Run"}]}

    monkeypatch.setattr(
        "api_service.api.routers.executions.schedule_preset_from_goal",
        lambda goal: GoalPresetSchedule(
            goal=goal, slug="goal-preset", inputs={}, reason="test", issue_key=None
        ),
    )
    monkeypatch.setattr(
        "api_service.services.presets.catalog.PresetCatalogService", Catalog
    )
    for test_client, service in _mm3788_client(profile):
        response = test_client.post(
            "/api/executions",
            json={
                "type": "workflow",
                "payload": {"workflow": {"goal": "Run a preset"}},
            },
        )

    assert response.status_code == 201, response.text
    parameters = service.create_execution.await_args.kwargs["initial_parameters"]
    assert captured["context"]["targetRuntime"] == "codex_cli"
    assert parameters["targetRuntime"] == "codex_cli"
    assert parameters["profileId"] == "subscription"
    default_ref.assert_awaited_once()


def test_mm3833_cli_envelope_with_a_forged_runtime_fails_before_effects() -> None:
    from moonmind.workflow_cli import build_execution_payload

    profile = _mm3788_provider_profile(
        profile_id="codex_minimax_team", runtime_id="codex_cli"
    )
    body = build_execution_payload(
        instructions="Forge an incompatible pair.",
        provider_profile="codex_minimax_team",
        idempotency_key="mm3833-cli-forged",
    )
    body["payload"]["targetRuntime"] = "claude_code"

    for test_client, service in _mm3788_client(profile):
        response = test_client.post("/api/executions", json=body)

    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "provider_profile_runtime_mismatch"
    service.create_execution.assert_not_awaited()


@pytest.mark.asyncio
async def test_mm3833_goal_preset_expands_with_the_profile_route(monkeypatch) -> None:
    """Preset steps inherit the runtime Create will admit, not the bare default."""

    from moonmind.workflows.executions.preset_goal_scheduler import GoalPresetSchedule

    monkeypatch.setattr(settings.workflow, "default_runtime", "omnigent")
    profile = _mm3788_provider_profile(
        profile_id="subscription", runtime_id="codex_cli"
    )
    captured: dict[str, Any] = {}

    class _CapturingCatalog:
        def __init__(self, session):
            self.session = session

        async def expand_template(self, **kwargs):
            captured.update(kwargs)
            return {"steps": [{"id": "step-1", "instructions": "Run"}]}

    monkeypatch.setattr(
        "api_service.api.routers.executions.schedule_preset_from_goal",
        lambda goal: GoalPresetSchedule(
            goal=goal, slug="goal-preset", inputs={}, reason="test", issue_key=None
        ),
    )
    monkeypatch.setattr(
        "api_service.services.presets.catalog.PresetCatalogService",
        _CapturingCatalog,
    )

    await _expand_goal_preset_for_workflow_submission(
        task_payload={
            "goal": "Expand one goal preset",
            "runtime": {"providerProfileRef": "subscription"},
        },
        request_payload={"repository": "MoonLadderStudios/MoonMind"},
        session=_ProfileRouteSession(profile),
        user=SimpleNamespace(id=uuid4(), is_superuser=False),
    )

    assert captured["context"]["targetRuntime"] == "codex_cli"


@pytest.mark.asyncio
async def test_mm3833_recurring_schedule_with_an_agent_profile_keeps_omnigent(
    monkeypatch,
) -> None:
    """An explicit Agent Profile is Omnigent intent, whatever the account's route."""

    monkeypatch.setattr(settings.workflow, "default_runtime", "omnigent")
    profile = _mm3788_provider_profile(
        profile_id="subscription", runtime_id="codex_cli"
    )
    request = _mm3833_recurring_request({"providerProfileRef": "subscription"})
    request["agentProfile"] = {
        "profileId": "team-codex",
        "version": 2,
        "providerProfileRef": "subscription",
    }

    metadata = await _resolve_recurring_runtime_metadata(
        request, session=_ProfileRouteSession(profile)
    )

    assert metadata["targetRuntime"] == "omnigent"
    assert metadata["runtimeCutover"]["selectionSource"] == "profile"


def test_mm3833_preset_expansion_and_admission_share_one_profile_route(
    monkeypatch,
) -> None:
    """A configuration activated mid-submission cannot split its Backend.

    Preset expansion previews the Profile's route before Create admits it; both
    must use one decision so expanded steps match the admitted workflow.
    """

    from api_service.db.models import OmnigentAgentProfile
    from moonmind.workflows.executions.preset_goal_scheduler import GoalPresetSchedule

    monkeypatch.setattr(settings.workflow, "default_runtime", "omnigent")
    profile = _mm3788_provider_profile(
        profile_id="subscription", runtime_id="codex_cli"
    )
    profile.credential_source = "oauth_volume"
    profile.runtime_materialization_mode = "oauth_home"
    activated = (
        SimpleNamespace(
            profile_id="activated", active_version=1, default_for_runtime=True
        ),
        SimpleNamespace(
            version=1,
            digest="sha256:" + "9" * 64,
            validation_result={"ready": True},
            document={
                "providerRequirements": {
                    "runtimeId": "codex_cli",
                    "credentialSource": "oauth_volume",
                    "materializationMode": "oauth_home",
                }
            },
        ),
    )
    configuration_reads: list[object] = []

    async def execute(statement: Any) -> SimpleNamespace:
        columns = getattr(statement, "column_descriptions", None) or []
        if any(column.get("entity") is OmnigentAgentProfile for column in columns):
            configuration_reads.append(statement)
            # The configuration is activated right after the first read.
            rows = [] if len(configuration_reads) == 1 else [activated]
            return SimpleNamespace(all=lambda: rows)
        return SimpleNamespace(all=lambda: [])

    captured: dict[str, Any] = {}

    class _CapturingCatalog:
        def __init__(self, session):
            self.session = session

        async def expand_template(self, **kwargs):
            captured.update(kwargs)
            return {"steps": [{"id": "step-1", "instructions": "Run"}]}

    monkeypatch.setattr(
        "api_service.api.routers.executions.schedule_preset_from_goal",
        lambda goal: GoalPresetSchedule(
            goal=goal, slug="goal-preset", inputs={}, reason="test", issue_key=None
        ),
    )
    monkeypatch.setattr(
        "api_service.services.presets.catalog.PresetCatalogService",
        _CapturingCatalog,
    )
    body = {
        "type": "workflow",
        "payload": {
            "workflow": {
                "goal": "Expand one goal preset",
                "runtime": {"providerProfileRef": "subscription"},
            },
        },
    }

    for test_client, service in _mm3788_client(profile, execute=execute):
        response = test_client.post("/api/executions", json=body)

    assert response.status_code == 201, response.text
    parameters = service.create_execution.await_args.kwargs["initial_parameters"]
    assert captured["context"]["targetRuntime"] == "codex_cli"
    assert parameters["targetRuntime"] == "codex_cli"


@pytest.mark.asyncio
async def test_mm3788_step_runtime_selection_rejects_cross_runtime_profile() -> None:
    steps = _normalize_task_steps(
        {
            "steps": [
                {
                    "id": "review",
                    "instructions": "Review with an incompatible profile.",
                    "runtime": {
                        "mode": "claude_code",
                        "profileId": "codex_minimax_team",
                    },
                }
            ]
        }
    )
    profile = _mm3788_provider_profile(
        profile_id="codex_minimax_team", runtime_id="codex_cli"
    )
    session = SimpleNamespace(get=AsyncMock(return_value=profile))

    with pytest.raises(HTTPException) as exc_info:
        await _resolve_step_runtime_selections(
            steps=steps,
            task_runtime={"mode": "codex_cli"},
            task_target_runtime="codex_cli",
            task_profile_id=None,
            session=session,
        )

    assert exc_info.value.status_code == 409
    assert exc_info.value.detail["code"] == "provider_profile_runtime_mismatch"
    assert exc_info.value.detail["profileId"] == "codex_minimax_team"
    assert exc_info.value.detail["selectedRuntime"] == "claude_code"


@pytest.mark.asyncio
async def test_mm3788_step_runtime_selection_rejects_inherited_cross_runtime_profile() -> None:
    """A step that overrides the runtime cannot inherit another runtime's profile."""

    steps = _normalize_task_steps(
        {
            "steps": [
                {
                    "id": "review",
                    "instructions": "Inherit the task profile under a new runtime.",
                    "runtime": {"mode": "claude_code"},
                }
            ]
        }
    )
    profile = _mm3788_provider_profile(
        profile_id="codex_minimax_team", runtime_id="codex_cli"
    )
    session = SimpleNamespace(get=AsyncMock(return_value=profile))

    with pytest.raises(HTTPException) as exc_info:
        await _resolve_step_runtime_selections(
            steps=steps,
            task_runtime={"mode": "codex_cli"},
            task_target_runtime="codex_cli",
            task_profile_id="codex_minimax_team",
            session=session,
        )

    assert exc_info.value.status_code == 409
    assert exc_info.value.detail["profileId"] == "codex_minimax_team"
    assert exc_info.value.detail["selectedRuntime"] == "claude_code"


@pytest.mark.asyncio
async def test_mm3788_step_runtime_selection_accepts_owned_profile() -> None:
    steps = _normalize_task_steps(
        {
            "steps": [
                {
                    "id": "review",
                    "instructions": "Review with the runtime's own profile.",
                    "runtime": {
                        "mode": "claude_code",
                        "profileId": "claude_minimax_team",
                    },
                }
            ]
        }
    )
    profile = _mm3788_provider_profile(
        profile_id="claude_minimax_team", runtime_id="claude_code"
    )
    session = SimpleNamespace(get=AsyncMock(return_value=profile))

    await _resolve_step_runtime_selections(
        steps=steps,
        task_runtime={"mode": "codex_cli"},
        task_target_runtime="codex_cli",
        task_profile_id=None,
        session=session,
    )

    assert steps[0]["runtime"]["mode"] == "claude_code"
    assert steps[0]["runtime"]["profileId"] == "claude_minimax_team"


# ---------------------------------------------------------------------------
# MoonLadderStudios/MoonMind#3788 — the raw ``CreateExecutionRequest`` branch of
# POST /api/executions is the alternate-client shape (the dashboard always sends
# the ``type``/``payload`` envelope). It reaches a launch through the same
# TemporalExecutionService.create_execution handoff, so the shared
# runtime-ownership invariant has to reject a mismatched pair there too.
# ---------------------------------------------------------------------------


@asynccontextmanager
async def _mm3788_raw_branch_context(
    tmp_path, *, db_name: str, profile_runtime_id: str = "codex_cli"
):
    """Yield a real service over real persistence with one seeded profile."""

    original_backend = settings.workflow.temporal_artifact_backend
    original_root = settings.workflow.temporal_artifact_root
    settings.workflow.temporal_artifact_backend = "local_fs"
    settings.workflow.temporal_artifact_root = str(tmp_path / "artifacts")
    db_url = f"sqlite+aiosqlite:///{tmp_path}/{db_name}.db"
    engine = create_async_engine(db_url, future=True)
    session_factory = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    try:
        async with session_factory() as session:
            session.add(
                ManagedAgentProviderProfile(
                    profile_id="codex_minimax_team",
                    runtime_id=profile_runtime_id,
                    provider_id="minimax",
                )
            )
            await session.commit()
            service = TemporalExecutionService(session)
            service._client_adapter.start_workflow = AsyncMock(
                return_value=SimpleNamespace(run_id="run-mm3788-raw")
            )
            user = SimpleNamespace(
                id=uuid4(),
                email="mm3788@example.com",
                is_active=True,
                is_superuser=True,
                roles=[],
            )
            yield session, service, user
    finally:
        await engine.dispose()
        settings.workflow.temporal_artifact_backend = original_backend
        settings.workflow.temporal_artifact_root = original_root


def _mm3788_raw_execution_request(
    *, target_runtime: str, profile_id: str
) -> dict[str, Any]:
    """A raw CreateExecutionRequest body — no ``type``/``payload`` envelope."""

    return {
        "workflowType": "MoonMind.UserWorkflow",
        "title": "MM-3788 raw branch launch",
        "initialParameters": {
            "targetRuntime": target_runtime,
            "profileId": profile_id,
            "workflow": {
                "instructions": "Launch with an explicit provider profile.",
                "runtime": {
                    "mode": target_runtime,
                    "providerProfileRef": profile_id,
                },
            },
        },
    }


async def _mm3788_post_raw_execution(
    *, service: TemporalExecutionService, session: AsyncSession, user, payload
):
    return await executions_module.create_execution(
        payload=payload,
        service=service,
        session=session,
        user=user,
        _submit_enabled=None,
        principal_context={},
        authorization=None,
        execution_fanout=None,
    )


@pytest.mark.asyncio
async def test_mm3788_raw_create_branch_rejects_profile_from_another_runtime(
    tmp_path,
) -> None:
    async with _mm3788_raw_branch_context(
        tmp_path, db_name="mm3788_raw_reject"
    ) as (session, service, user):
        with pytest.raises(HTTPException) as exc_info:
            await _mm3788_post_raw_execution(
                service=service,
                session=session,
                user=user,
                payload=_mm3788_raw_execution_request(
                    target_runtime="claude_code", profile_id="codex_minimax_team"
                ),
            )

        assert exc_info.value.status_code == 409
        detail = exc_info.value.detail
        # The 409 contract is identical to every other authoring boundary.
        assert detail["code"] == "provider_profile_runtime_mismatch"
        assert detail["profileId"] == "codex_minimax_team"
        assert detail["profileRuntime"] == "codex_cli"
        assert detail["selectedRuntime"] == "claude_code"
        # Nothing launched and nothing persisted.
        service._client_adapter.start_workflow.assert_not_awaited()
        records = (
            await session.execute(select(TemporalExecutionCanonicalRecord))
        ).scalars().all()
        assert records == []


@pytest.mark.asyncio
async def test_mm3788_raw_create_branch_accepts_profile_owned_by_the_runtime(
    tmp_path,
) -> None:
    async with _mm3788_raw_branch_context(
        tmp_path, db_name="mm3788_raw_accept"
    ) as (session, service, user):
        response = await _mm3788_post_raw_execution(
            service=service,
            session=session,
            user=user,
            payload=_mm3788_raw_execution_request(
                target_runtime="codex_cli", profile_id="codex_minimax_team"
            ),
        )

        assert response.workflow_id.startswith("mm:")
        stored = await session.get(
            TemporalExecutionCanonicalRecord, response.workflow_id
        )
        assert stored is not None


@pytest.mark.asyncio
async def test_mm3788_raw_create_branch_rejects_unready_shared_profile(
    tmp_path,
) -> None:
    """Canonical raw requests reach the compiler without bypassing readiness."""

    async with _mm3788_raw_branch_context(
        tmp_path, db_name="mm3788_raw_omnigent"
    ) as (session, service, user):
        with pytest.raises(HTTPException) as exc_info:
            await _mm3788_post_raw_execution(
                service=service,
                session=session,
                user=user,
                payload=_mm3788_raw_execution_request(
                    target_runtime="omnigent", profile_id="codex_minimax_team"
                ),
            )

        assert exc_info.value.status_code == 422
        assert exc_info.value.detail == {
            "code": "invalid_execution_request",
            "message": "selected provider profile is not launch-ready",
        }
        service._client_adapter.start_workflow.assert_not_awaited()


def _mm3788_conflicting_runtime_request(
    *, target_runtime: str, nested_runtime_mode: str, profile_id: str
) -> dict[str, Any]:
    """A raw body whose two runtime fields disagree.

    The worker resolves ``workflow.runtime.mode`` before the payload-level
    ``targetRuntime``, so this is the shape that decides which runtime actually
    executes the task.
    """

    return {
        "workflowType": "MoonMind.UserWorkflow",
        "title": "MM-3788 conflicting runtime fields",
        "initialParameters": {
            "targetRuntime": target_runtime,
            "profileId": profile_id,
            "workflow": {
                "instructions": "Launch with an explicit provider profile.",
                "runtime": {
                    "mode": nested_runtime_mode,
                    "providerProfileRef": profile_id,
                },
            },
        },
    }


@pytest.mark.asyncio
async def test_mm3788_raw_create_branch_honors_the_runtime_block_over_target_runtime(
    tmp_path,
) -> None:
    """The guard resolves the runtime the worker resolves, not the other field.

    ``targetRuntime`` names the profile's own runtime, so reading it first would
    approve the pair; the worker then executes the task as ``claude_code`` with a
    Codex-owned profile.
    """

    async with _mm3788_raw_branch_context(
        tmp_path, db_name="mm3788_raw_conflict"
    ) as (session, service, user):
        with pytest.raises(HTTPException) as exc_info:
            await _mm3788_post_raw_execution(
                service=service,
                session=session,
                user=user,
                payload=_mm3788_conflicting_runtime_request(
                    target_runtime="codex_cli",
                    nested_runtime_mode="claude_code",
                    profile_id="codex_minimax_team",
                ),
            )

        assert exc_info.value.status_code == 409
        detail = exc_info.value.detail
        assert detail["code"] == "provider_profile_runtime_mismatch"
        assert detail["profileRuntime"] == "codex_cli"
        # The runtime the worker would have executed, not the payload-level one.
        assert detail["selectedRuntime"] == "claude_code"
        service._client_adapter.start_workflow.assert_not_awaited()


@pytest.mark.asyncio
async def test_mm3788_raw_create_branch_rejects_a_nested_omnigent_runtime_conflict(
    tmp_path,
) -> None:
    """A nested ``omnigent`` mode does not waive the other authored runtime.

    Neither runtime launches: the nested mode wins the worker's precedence.
    This conflicting alias shape retains the serialized adapter, which rejects
    Omnigent without a compiler-owned plan.
    """

    async with _mm3788_raw_branch_context(
        tmp_path, db_name="mm3788_raw_nested_omnigent"
    ) as (session, service, user):
        with pytest.raises(HTTPException) as exc_info:
            await _mm3788_post_raw_execution(
                service=service,
                session=session,
                user=user,
                payload=_mm3788_conflicting_runtime_request(
                    target_runtime="claude_code",
                    nested_runtime_mode="omnigent",
                    profile_id="codex_minimax_team",
                ),
            )

        assert exc_info.value.status_code == 422
        assert exc_info.value.detail["code"] == "omnigent_product_boundary_required"
        service._client_adapter.start_workflow.assert_not_awaited()


@pytest.mark.asyncio
async def test_mm3788_raw_create_branch_rejects_a_profile_with_no_runtime_owner(
    tmp_path,
) -> None:
    """A whitespace ``runtime_id`` is ambiguous authority, not a free pass.

    ``ProviderProfileCreate.runtime_id`` accepts a blank string, so this row is
    reachable through the provider-profile API. Treating it as "nothing to
    compare" would let it launch under every runtime.
    """

    async with _mm3788_raw_branch_context(
        tmp_path,
        db_name="mm3788_raw_unowned",
        profile_runtime_id="   ",
    ) as (session, service, user):
        with pytest.raises(HTTPException) as exc_info:
            await _mm3788_post_raw_execution(
                service=service,
                session=session,
                user=user,
                payload=_mm3788_raw_execution_request(
                    target_runtime="codex_cli", profile_id="codex_minimax_team"
                ),
            )

        assert exc_info.value.status_code == 409
        detail = exc_info.value.detail
        assert detail["code"] == "provider_profile_runtime_mismatch"
        assert detail["profileRuntime"] == ""
        assert detail["selectedRuntime"] == "codex_cli"
        assert detail["message"] == (
            "Provider Profile 'codex_minimax_team' does not declare an owning "
            "runtime and cannot be used with runtime 'codex_cli'."
        )
        service._client_adapter.start_workflow.assert_not_awaited()


# ---------------------------------------------------------------------------
# MoonLadderStudios/MoonMind#3935 — an Omnigent execution has one lifecycle
# owner: the task/workflow envelope that compiles and persists the immutable
# execution plan. Canonical raw inputs use that compiler; retained native shapes
# still reject Omnigent before reaching the legacy no-plan session supervisor.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mm3935_raw_branch_requires_the_default_omnigent_profile(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Omitting the runtime is the documented default, not a second lane."""

    monkeypatch.setattr(settings.workflow, "default_runtime", "omnigent")

    async with _mm3788_raw_branch_context(
        tmp_path, db_name="mm3935_raw_default_omnigent"
    ) as (session, service, user):
        with pytest.raises(HTTPException) as exc_info:
            await _mm3788_post_raw_execution(
                service=service,
                session=session,
                user=user,
                # No Profile or runtime intent: the configured default applies.
                payload={
                    "workflowType": "MoonMind.UserWorkflow",
                    "idempotencyKey": "mm3935-raw-default",
                    "initialParameters": {
                        "task": {
                            "instructions": "Run with the default runtime.",
                        },
                    },
                },
            )

        assert exc_info.value.status_code == 409
        assert exc_info.value.detail == "default Omnigent Agent Profile is unavailable"
        service._client_adapter.start_workflow.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "initial_parameters,expected_code",
    [
        (
            {"task": {"instructions": "Nested mode.", "runtime": {"mode": "omnigent"}}},
            "invalid_execution_request",
        ),
        (
            {"task": {"instructions": "Nested target.", "targetRuntime": "omnigent"}},
            "omnigent_product_boundary_required",
        ),
        (
            {"instructions": "Runtime block.", "runtime": {"mode": "omnigent"}},
            "omnigent_product_boundary_required",
        ),
    ],
    ids=["nested-runtime-mode", "nested-target-runtime", "runtime-mode"],
)
async def test_mm3935_raw_branch_never_launches_an_uncompiled_omnigent_runtime(
    tmp_path,
    initial_parameters: dict[str, Any],
    expected_code: str,
) -> None:
    """Compiler and retained raw shapes both preserve their launch safeguards."""

    async with _mm3788_raw_branch_context(
        tmp_path, db_name="mm3935_raw_nested_omnigent"
    ) as (session, service, user):
        with pytest.raises(HTTPException) as exc_info:
            await _mm3788_post_raw_execution(
                service=service,
                session=session,
                user=user,
                payload={
                    "workflowType": "MoonMind.UserWorkflow",
                    "idempotencyKey": "mm3935-raw-nested",
                    "initialParameters": initial_parameters,
                },
            )

        assert exc_info.value.status_code == 422
        assert exc_info.value.detail["code"] == expected_code
        if expected_code == "invalid_execution_request":
            assert exc_info.value.detail["message"] == (
                "A Provider Profile for 'codex_cli' is required to preserve the "
                "configured harness and account. Select or configure that Profile "
                "before starting new work."
            )
        service._client_adapter.start_workflow.assert_not_awaited()


@pytest.mark.asyncio
async def test_mm3935_raw_branch_keeps_an_explicit_managed_runtime(
    tmp_path,
) -> None:
    """A named non-Omnigent runtime is not affected by the Omnigent default."""

    async with _mm3788_raw_branch_context(
        tmp_path, db_name="mm3935_raw_managed"
    ) as (session, service, user):
        response = await _mm3788_post_raw_execution(
            service=service,
            session=session,
            user=user,
            payload=_mm3788_raw_execution_request(
                target_runtime="codex_cli", profile_id="codex_minimax_team"
            ),
        )

        assert response.workflow_id.startswith("mm:")
        service._client_adapter.start_workflow.assert_awaited_once()


def _mm3935_post_through_plan_owner(
    test_client: TestClient,
    service: AsyncMock,
    payload: dict[str, Any],
    *,
    db_session: Any = None,
) -> tuple[Any, AsyncMock, OmnigentExecutionPlanBinding]:
    """POST one create request with the deployment-default Agent Profile."""

    service.create_execution.return_value = _build_execution_record()
    provider_profile = SimpleNamespace(
        profile_id="codex-openai-oauth",
        provider_id="openai",
        runtime_id="codex_cli",
        default_model=None,
        default_effort=None,
    )
    if db_session is None:
        db_session = SimpleNamespace(
            # The idempotency reservation finds no admitted record; the plan
            # compiler then loads the default Agent Profile's Provider Profile.
            get=AsyncMock(side_effect=[None, provider_profile, None]),
            commit=AsyncMock(),
            refresh=AsyncMock(),
        )
    test_client.app.dependency_overrides[get_async_session] = lambda: db_session
    snapshot = {
        "schemaVersion": "moonmind.omnigent-agent-profile-snapshot.v1",
        "profileId": "omnigent-bootstrap-default",
        "version": 1,
        "digest": "sha256:" + "a" * 64,
        "providerProfileRef": "codex-openai-oauth",
        "executionProfileRef": "omnigent-codex@1",
        "launchPolicyRef": "codex-on-demand@1",
        "agentId": "upstream-codex-agent",
        "document": {
            "model": {"settings": {}},
            "rag": {},
            "capture": {"stream": True},
            "workspace": {"mutation": "allowed"},
        },
    }
    plan_binding = OmnigentExecutionPlanBinding(
        planRef="omnigent-execution-plan:sha256:" + "b" * 64,
        planDigest="sha256:" + "b" * 64,
        planArtifactRef="art_cli_plan",
        taskInputSnapshotRef="art_cli_task",
        taskInputSnapshotDigest="sha256:" + "c" * 64,
    )
    compile_plan = AsyncMock(
        return_value=_compiled_plan_result(
            binding=plan_binding,
            artifact_refs=("art_profile", "art_skills", "art_cli_plan"),
            resolved_skillset_ref="art_skills",
        )
    )
    with (
        patch(
            "api_service.api.routers.executions."
            "resolve_default_agent_profile_snapshot",
            new=AsyncMock(return_value=snapshot),
        ),
        patch(
            "api_service.services.omnigent_execution_plan_service."
            "persist_json_artifact",
            new=AsyncMock(return_value=("art_cli_task", "sha256:" + "c" * 64)),
        ),
        patch(
            "api_service.services.omnigent_execution_plan_service."
            "compile_and_persist_execution_plan",
            new=compile_plan,
        ),
        patch(
            "api_service.api.routers.executions.get_temporal_artifact_service",
            return_value=SimpleNamespace(),
        ),
    ):
        response = test_client.post("/api/executions", json=payload)
    return response, compile_plan, plan_binding


def test_mm3935_cli_run_payload_reaches_the_plan_owner(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`moonmind workflow run` compiles the same immutable plan as Create."""

    from moonmind.workflow_cli import build_execution_payload

    monkeypatch.setattr(settings.workflow, "default_runtime", "omnigent")

    test_client, service, _user = client
    response, compile_plan, plan_binding = _mm3935_post_through_plan_owner(
        test_client,
        service,
        build_execution_payload(
            instructions="Make the bounded deterministic change.",
            title="CLI run",
            repository="MoonLadderStudios/MoonMind",
            publish_mode="none",
            idempotency_key="mm3935-cli",
        ),
    )

    assert response.status_code == 201, response.text
    compile_plan.assert_awaited_once()
    service.create_execution.assert_awaited_once()
    kwargs = service.create_execution.await_args.kwargs
    initial_parameters = kwargs["initial_parameters"]
    assert initial_parameters["requestType"] == "task"
    assert initial_parameters["targetRuntime"] == "omnigent"
    assert initial_parameters["omnigentExecutionPlan"]["planRef"] == (
        plan_binding.plan_ref
    )
    assert initial_parameters["instructions"] == (
        "Make the bounded deterministic change."
    )
    assert kwargs["title"] == "CLI run"
    assert kwargs["idempotency_key"] == "mm3935-cli"


@pytest.mark.parametrize("entrypoint", ["api", "cli"])
def test_saved_omnigent_runtime_reaches_the_plan_owner(
    client, settings_overrides, entrypoint
) -> None:
    from api_service.db.models import SettingsOverride
    from moonmind.workflow_cli import build_execution_payload

    saved = SettingsOverride(key="workflow.default_runtime", value_json="omnigent")
    settings_overrides[saved.key] = saved
    body = (
        build_execution_payload(instructions="Use the saved Omnigent backend.")
        if entrypoint == "cli"
        else {
            "type": "workflow",
            "payload": {
                "workflow": {"instructions": "Use the saved Omnigent backend."}
            },
        }
    )
    test_client, service, _user = client
    provider = _mm3788_provider_profile(
        profile_id="codex-openai-oauth", runtime_id="codex_cli"
    )
    provider.provider_id = "openai"
    session = SimpleNamespace(
        get=AsyncMock(
            side_effect=lambda model, key: (
                provider
                if model is ManagedAgentProviderProfile and key == provider.profile_id
                else None
            )
        ),
        commit=AsyncMock(),
        refresh=AsyncMock(),
    )
    response, compile_plan, plan_binding = _mm3935_post_through_plan_owner(
        test_client, service, body, db_session=session
    )

    assert response.status_code == 201, response.text
    compile_plan.assert_awaited_once()
    parameters = service.create_execution.await_args.kwargs["initial_parameters"]
    assert parameters["targetRuntime"] == "omnigent"
    assert parameters["runtimeCutover"]["selectionSource"] == "rollout_default"
    assert parameters["omnigentExecutionPlan"]["planRef"] == plan_binding.plan_ref
    assert settings.workflow.default_runtime == "codex_cli"


class _Mm3833AgentProfileAdmissionSession:
    """Create's session around the real Agent Profile snapshot resolver.

    The Agent Profile, its immutable version and the Provider Profile are the
    selection-boundary fixture; this adds only what Create itself reads: the
    idempotency lookup, the named Provider Profile, and the commit.
    """

    def __init__(self) -> None:
        from tests.unit.services.test_omnigent_agent_profile_selection import _Session

        self.selection = _Session()
        self.commit = AsyncMock()
        self.refresh = AsyncMock()

    async def get(self, model: Any, key: Any) -> Any:
        if model is ManagedAgentProviderProfile:
            provider = self.selection.provider
            return provider if key == provider.profile_id else None
        return await self.selection.get(model, key)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.selection, name)


@pytest.mark.parametrize(
    "cli_shape",
    ["current", "agent_profile_only"],
)
def test_mm3833_cli_agent_profile_reaches_snapshot_resolution_with_its_account(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
    monkeypatch: pytest.MonkeyPatch,
    cli_shape: str,
) -> None:
    """`--agent-profile` with `--provider-profile` is admitted like the form.

    The pre-change CLI sent ``agentProfile: {profileId}`` alone; the server's
    snapshot resolver rejects that before any effect, because the Agent
    Profile cannot be resolved without the account it runs against.
    """

    from moonmind.workflow_cli import build_execution_payload

    monkeypatch.setattr(settings.workflow, "default_runtime", "omnigent")
    payload = build_execution_payload(
        instructions="Run the named configuration on the named account.",
        agent_profile="team-codex",
        provider_profile="oauth-team",
        idempotency_key=f"mm3833-cli-agent-profile-{cli_shape}",
    )
    if cli_shape == "agent_profile_only":
        payload["payload"]["agentProfile"].pop("providerProfileRef")
    assert payload["payload"]["agentProfile"]["profileId"] == "team-codex"

    test_client, service, _user = client
    session = _Mm3833AgentProfileAdmissionSession()
    response, compile_plan, plan_binding = _mm3935_post_through_plan_owner(
        test_client, service, payload, db_session=session
    )

    if cli_shape == "agent_profile_only":
        assert response.status_code == 422, response.text
        assert response.json()["detail"] == (
            "agentProfile.providerProfileRef is required"
        )
        compile_plan.assert_not_awaited()
        service.create_execution.assert_not_awaited()
        assert session.selection.added == []
        return

    assert response.status_code == 201, response.text
    compile_plan.assert_awaited_once()
    service.create_execution.assert_awaited_once()
    initial_parameters = service.create_execution.await_args.kwargs[
        "initial_parameters"
    ]
    assert initial_parameters["targetRuntime"] == "omnigent"
    snapshot = initial_parameters["agentProfileSnapshot"]
    assert snapshot["profileId"] == "team-codex"
    assert snapshot["version"] == 2
    assert snapshot["providerProfileRef"] == "oauth-team"
    assert initial_parameters["omnigentExecutionPlan"]["planRef"] == (
        plan_binding.plan_ref
    )
    # The resolver persisted exactly this snapshot as the workflow's usage.
    (usage,) = session.selection.added
    assert usage.effective_snapshot == snapshot


class _Mm3833HistoricalAgentProfileSession(_Mm3833AgentProfileAdmissionSession):
    """Version 2 stays launch-ready, but version 3 is now the active one."""

    def __init__(self) -> None:
        super().__init__()
        self.selection.profile.active_version = 3

    async def execute(self, statement: Any) -> Any:
        result = await self.selection.execute(statement)
        # Only active versions are loaded for an unpinned Provider Profile.
        rows = [
            row
            for row in result.all()
            if not (
                len(row) == 2
                and row[0] is self.selection.profile
                and row[1].version != row[0].active_version
            )
        ]
        return SimpleNamespace(all=lambda: rows)


def test_mm3833_explicit_historical_agent_profile_keeps_the_omnigent_route(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A selected historical version is not reinterpreted as a direct Profile."""

    from moonmind.workflow_cli import build_execution_payload

    monkeypatch.setattr(settings.workflow, "default_runtime", "omnigent")
    payload = build_execution_payload(
        instructions="Run the named historical configuration.",
        agent_profile="team-codex",
        provider_profile="oauth-team",
        idempotency_key="mm3833-historical-agent-profile",
    )
    payload["payload"]["agentProfile"]["version"] = 2

    test_client, service, _user = client
    response, compile_plan, _plan_binding = _mm3935_post_through_plan_owner(
        test_client,
        service,
        payload,
        db_session=_Mm3833HistoricalAgentProfileSession(),
    )

    assert response.status_code == 201, response.text
    compile_plan.assert_awaited_once()
    initial_parameters = service.create_execution.await_args.kwargs[
        "initial_parameters"
    ]
    assert initial_parameters["targetRuntime"] == "omnigent"
    assert initial_parameters["agentProfileSnapshot"]["version"] == 2


def test_mm3935_cli_extra_params_survive_plan_admission(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`--param key=value` reaches the persisted task instead of being dropped."""

    from moonmind.workflow_cli import build_execution_payload

    monkeypatch.setattr(settings.workflow, "default_runtime", "omnigent")

    test_client, service, _user = client
    response, compile_plan, _plan_binding = _mm3935_post_through_plan_owner(
        test_client,
        service,
        build_execution_payload(
            instructions="Honor the extra constraint.",
            extra_params={"customConstraint": "value"},
            idempotency_key="mm3935-cli-params",
        ),
    )

    assert response.status_code == 201, response.text
    compile_plan.assert_awaited_once()
    initial_parameters = service.create_execution.await_args.kwargs[
        "initial_parameters"
    ]
    assert initial_parameters["workflow"]["inputs"] == {"customConstraint": "value"}


def test_mm3935_cli_retry_reconciles_before_mutable_admission(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An uncertain CLI submission reconciles to its admitted workflow.

    The first attempt was admitted but its acknowledgment was lost; before the
    operator retries with the same request ID the named Provider Profile is
    deleted. The retry must return the admitted workflow, not an admission
    error from current catalog state.
    """

    from moonmind.workflow_cli import build_execution_payload

    monkeypatch.setattr(settings.workflow, "default_runtime", "omnigent")

    test_client, service, user = client
    admitted = _build_execution_record()
    looked_up: list[tuple[Any, Any]] = []

    async def _get(model: Any, key: Any) -> Any:
        looked_up.append((model, key))
        if model is TemporalExecutionCanonicalRecord:
            return admitted
        return None

    test_client.app.dependency_overrides[get_async_session] = lambda: (
        SimpleNamespace(get=_get, commit=AsyncMock(), refresh=AsyncMock())
    )
    service.ensure_create_started.return_value = admitted

    response = test_client.post(
        "/api/executions",
        json=build_execution_payload(
            instructions="Make the bounded deterministic change.",
            provider_profile="deleted-profile",
            idempotency_key="mm3935-cli-retry",
        ),
    )

    assert response.status_code == 201, response.text
    assert response.json()["workflowId"] == admitted.workflow_id
    assert looked_up == [
        (
            TemporalExecutionCanonicalRecord,
            f"mm:{uuid5(NAMESPACE_URL, f'{user.id}:user-workflow:mm3935-cli-retry')}",
        )
    ]
    service.create_execution.assert_not_awaited()
    service.ensure_create_started.assert_awaited_once_with(admitted)


@pytest.mark.parametrize("account_free", [False, True])
def test_mm3935_journey_submission_reaches_the_plan_owner(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
    monkeypatch: pytest.MonkeyPatch,
    account_free: bool,
) -> None:
    """The Compose journey's deferred task is admitted by the plan owner.

    ``tools/single_user_journey_checks.py`` runs in integration CI against a
    default install, whose runtime default is Omnigent. Its exact payload must
    be accepted, persist the plan, and keep its deferred start and title.
    """

    from tools.single_user_journey_checks import journey_submission

    monkeypatch.setattr(settings.workflow, "default_runtime", "omnigent")

    scheduled_for = datetime.now(UTC) + timedelta(hours=1)
    test_client, service, _user = client
    if account_free:
        from api_service.auth_providers import get_instance_access_optional
        from moonmind.security.operator_admission import resolve_operator_admission

        admission = resolve_operator_admission(
            client_host="127.0.0.1", host_header="localhost", environ={}
        )
        test_client.app.dependency_overrides[get_instance_access_optional] = (
            lambda: admission
        )
        service.find_create_execution.return_value = None
    response, compile_plan, plan_binding = _mm3935_post_through_plan_owner(
        test_client,
        service,
        journey_submission(
            title="single-user journey fresh",
            scheduled_for=scheduled_for,
            idempotency_key="mm3935-journey",
        ),
    )

    assert response.status_code == 201, response.text
    compile_plan.assert_awaited_once()
    service.create_execution.assert_awaited_once()
    kwargs = service.create_execution.await_args.kwargs
    initial_parameters = kwargs["initial_parameters"]
    assert initial_parameters["targetRuntime"] == "omnigent"
    assert initial_parameters["omnigentExecutionPlan"]["planRef"] == (
        plan_binding.plan_ref
    )
    assert kwargs["title"] == "single-user journey fresh"
    assert kwargs["idempotency_key"] == "mm3935-journey"
    assert kwargs["scheduled_for"] == scheduled_for
    assert kwargs["start_delay"] is not None


# ---------------------------------------------------------------------------
# MoonLadderStudios/MoonMind#3788 — a recovery destination inherits the source
# execution's authored runtime and Provider Profile and reaches a launch through
# the same TemporalExecutionService.create_execution handoff. A pair persisted
# before the shared invariant existed (or one whose profile was recreated under
# another runtime) is rejected there, so the recovery routes must surface the
# identical 409 contract every other launch-authoring path returns instead of an
# unmapped server error.
# ---------------------------------------------------------------------------


def _mm3788_legacy_recovery_parameters() -> dict[str, Any]:
    """Source parameters carrying a pair persisted before the invariant."""

    return {
        "targetRuntime": "claude_code",
        "workflow": {
            "instructions": "Recover the failed step.",
            "runtime": {
                "mode": "claude_code",
                "providerProfileRef": "codex_minimax_team",
            },
        },
    }


# ---------------------------------------------------------------------------
# MoonLadderStudios/MoonMind#3835 — a per-step runtime override is new admission
# in its own right. The top-level selection gate only covers the
# workflow runtime, so a direct ``steps[i].runtime.mode`` under an allowed
# top-level runtime must not bypass the direct-lane cutoff.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mm3835_step_runtime_override_is_held_to_the_direct_lane_cutoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MOONMIND_CODEX_DIRECT_RETIRED_AT", "2026-01-01T00:00:00Z")
    steps = _normalize_task_steps(
        {
            "steps": [
                {
                    "id": "review",
                    "instructions": "Override to the retired direct lane.",
                    "runtime": {"mode": "codex_cli"},
                }
            ]
        }
    )

    with pytest.raises(HTTPException) as exc_info:
        await _resolve_step_runtime_selections(
            steps=steps,
            task_runtime={"mode": "omnigent"},
            task_target_runtime="omnigent",
            task_profile_id=None,
            session=None,
        )

    assert exc_info.value.status_code == 422
    assert exc_info.value.detail["code"] == "invalid_execution_request"
    assert "codex_direct_retired_by_deployment_cutoff:codex_cli" in (
        exc_info.value.detail["message"]
    )
    assert "steps[0].runtime.mode" in exc_info.value.detail["message"]


@pytest.mark.asyncio
async def test_mm3835_step_runtime_override_is_allowed_while_no_cutoff_applies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only the deployment cutoff closes a direct step override."""

    monkeypatch.delenv("MOONMIND_CODEX_DIRECT_RETIRED_AT", raising=False)
    steps = _normalize_task_steps(
        {
            "steps": [
                {
                    "id": "review",
                    "instructions": "Override to the still-open direct lane.",
                    "runtime": {"mode": "codex_cli"},
                }
            ]
        }
    )

    await _resolve_step_runtime_selections(
        steps=steps,
        task_runtime={"mode": "omnigent"},
        task_target_runtime="omnigent",
        task_profile_id=None,
        session=None,
    )

    assert steps[0]["runtime"]["mode"] == "codex_cli"


@pytest.mark.parametrize(
    "serializer", [_serialize_execution, _serialize_execution_list_item]
)
@pytest.mark.parametrize(
    "state", [MoonMindWorkflowState.COMPLETED, MoonMindWorkflowState.FAILED]
)
@pytest.mark.parametrize("disposition", [None, "gated_continuation", "unknown"])
def test_completion_disposition_does_not_change_terminal_lifecycle(
    serializer, state, disposition
):
    record = _build_execution_record(state=state)
    record.close_status = TemporalExecutionCloseStatus.COMPLETED
    record.memo["completionDisposition"] = disposition
    payload = serializer(record).model_dump(by_alias=True, mode="json")
    expected = (
        "gated_continuation"
        if state == MoonMindWorkflowState.COMPLETED
        and disposition == "gated_continuation"
        else None
    )
    assert payload["completionDisposition"] == expected
    assert payload["temporalStatus"] == "completed"
    assert payload["state"] == state.value


def test_create_execution_rejects_branch_publish_for_read_only_plan(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    """Reproduces mm:df00c049: a read-only plan admitted with publishMode branch.

    The run executed its single read step and then failed finalizing with
    "branch publish outcome unknown". Contract source:
    docs/Workflows/WorkflowPublishing.md PUBLISH-004.
    """

    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "repository": "MoonLadderStudios/MoonMind",
                "publishMode": "branch",
                "workflow": {
                    "instructions": "Resolve the target pull request.",
                    "runtime": {"mode": "codex"},
                    "publish": {"mode": "branch"},
                    "steps": [
                        {
                            "id": "tpl:pr-review-resolve:01",
                            "title": "Resolve target pull request",
                            "type": "tool",
                            "repositoryOperation": "read",
                            "instructions": "Resolve the target pull request.",
                            "tool": {
                                "id": "github.resolve_pull_request_target",
                                "inputs": {"pullRequest": "831"},
                            },
                        }
                    ],
                },
            },
        },
    )

    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["code"] == "invalid_execution_request"
    assert "repositoryOperation" in detail["message"]
    service.create_execution.assert_not_awaited()


def test_create_execution_allows_read_only_plan_without_managed_publish(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    """The preset's declared publish policy still admits the same plan."""

    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "repository": "MoonLadderStudios/MoonMind",
                "publishMode": "none",
                "workflow": {
                    "instructions": "Resolve the target pull request.",
                    "runtime": {"mode": "codex"},
                    "publish": {"mode": "none"},
                    "steps": [
                        {
                            "id": "tpl:pr-review-resolve:01",
                            "title": "Resolve target pull request",
                            "type": "tool",
                            "repositoryOperation": "read",
                            "instructions": "Resolve the target pull request.",
                            "tool": {
                                "id": "github.resolve_pull_request_target",
                                "inputs": {"pullRequest": "831"},
                            },
                        }
                    ],
                },
            },
        },
    )

    assert response.status_code == 201
    initial_parameters = service.create_execution.call_args.kwargs[
        "initial_parameters"
    ]
    assert initial_parameters["publishMode"] == "none"


def test_create_execution_rejects_recurring_read_only_plan_with_branch_publish(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
) -> None:
    """A recurring schedule returns before the task-shaped check.

    Left unguarded it would repeat the guaranteed late failure on every tick.
    """

    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()

    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "repository": "MoonLadderStudios/MoonMind",
                "publishMode": "branch",
                "schedule": {"mode": "recurring", "cron": "0 3 * * *"},
                "workflow": {
                    "instructions": "Resolve the target pull request.",
                    "runtime": {"mode": "codex"},
                    "publish": {"mode": "branch"},
                    "steps": [
                        {
                            "id": "tpl:pr-review-resolve:01",
                            "title": "Resolve target pull request",
                            "type": "tool",
                            "repositoryOperation": "read",
                            "instructions": "Resolve the target pull request.",
                            "tool": {
                                "id": "github.resolve_pull_request_target",
                                "inputs": {"pullRequest": "831"},
                            },
                        }
                    ],
                },
            },
        },
    )

    assert response.status_code == 422
    assert "repositoryOperation" in response.json()["detail"]["message"]


@pytest.mark.parametrize(
    "saved_strict, changed_selection, expected_status",
    [
        (True, False, 200),
        (True, True, 422),
        (False, False, 422),
    ],
)
def test_4636_update_strict_requires_unchanged_server_saved_intent(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
    monkeypatch: pytest.MonkeyPatch,
    saved_strict: bool,
    changed_selection: bool,
    expected_status: int,
) -> None:
    from copy import deepcopy

    test_client, service, _user = client
    monkeypatch.setattr(settings.temporal_dashboard, "actions_enabled", True)
    test_client.app.dependency_overrides[get_async_session] = lambda: None
    runtime = {"modelTier": 3, "tierFallback": "strict"}
    record = _build_execution_record(has_workflow_input_snapshot=False)
    record.parameters = {
        "workflow": {
            "instructions": "Original instructions",
            "runtime": dict(runtime) if saved_strict else {"modelTier": 3},
        }
    }
    before = deepcopy(record.parameters)
    service.describe_execution.return_value = record
    service.update_execution.return_value = {
        "workflow_id": record.workflow_id,
        "accepted": True,
        "applied": "immediate",
        "message": "ok",
    }
    if changed_selection:
        # Explicit null changes authored presence even with the same ordinal.
        runtime["effort"] = None
    response = test_client.post(
        f"/api/executions/{record.workflow_id}/update",
        json={
            "updateName": "RequestRerun",
            "parametersPatch": {
                "workflow": {
                    "instructions": "Unrelated instruction edit for MoonMind#4636",
                    "runtime": runtime,
                    "legacy": True,
                }
            },
        },
    )
    assert response.status_code == expected_status, response.json()
    assert record.parameters == before
    if expected_status == 200:
        service.update_execution.assert_awaited_once()
        assert (
            service.update_execution.await_args.kwargs["parameters_patch"]["workflow"][
                "runtime"
            ]
            == runtime
        )
    else:
        service.update_execution.assert_not_awaited()
        assert "new strict selections" in response.json()["detail"]["message"]


@pytest.mark.parametrize("operation", ["create", "update"])
def test_4636_input_artifact_cannot_introduce_new_strict_intent(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
) -> None:
    test_client, service, _user = client
    monkeypatch.setattr(settings.temporal_dashboard, "actions_enabled", True)
    record = _build_execution_record(has_workflow_input_snapshot=False)
    record.parameters = {"workflow": {"instructions": "Work"}}
    record.input_ref = None
    service.create_execution.return_value = record
    service.describe_execution.return_value = record
    service.update_execution.return_value = {
        "workflow_id": record.workflow_id,
        "accepted": True,
        "applied": "immediate",
        "message": "ok",
    }
    test_client.app.dependency_overrides[get_async_session] = _empty_session_override
    artifact_service = SimpleNamespace(
        read=AsyncMock(
            return_value=(
                SimpleNamespace(artifact_id="art-new-4636"),
                json.dumps(
                    {
                        "workflow": {
                            "instructions": "Work",
                            "runtime": {
                                "modelTier": 2,
                                "tierFallback": "strict",
                            },
                        },
                        "legacy": True,
                    }
                ).encode(),
            )
        )
    )
    monkeypatch.setattr(
        "api_service.api.routers.executions.get_temporal_artifact_service",
        _caller_owned_artifact_factory(artifact_service),
    )
    monkeypatch.setattr(
        "api_service.api.routers.executions._persist_original_workflow_input_snapshot_from_parameters",
        AsyncMock(return_value=""),
    )
    if operation == "create":
        response = test_client.post(
            "/api/executions",
            json={
                "workflowType": "MoonMind.UserWorkflow",
                "inputArtifactRef": "art-new-4636",
                "initialParameters": record.parameters,
            },
        )
    else:
        response = test_client.post(
            f"/api/executions/{record.workflow_id}/update",
            json={
                "updateName": "RequestRerun",
                "inputArtifactRef": "art-new-4636",
            },
        )
    assert response.status_code == 422, response.json()
    assert "new strict selections" in response.json()["detail"]["message"]
    service.create_execution.assert_not_awaited()
    service.update_execution.assert_not_awaited()


@pytest.mark.parametrize(
    "saved_inline, submitted_runtime, current_snapshot_runtime, expected_status",
    [
        ({"mode": "codex_cli"}, {"modelTier": 2, "tierFallback": "strict"}, None, 200),
        ({"model": None, "effort": None}, None, None, 422),
        (
            {"mode": "codex_cli"},
            {"modelTier": 2, "tierFallback": "strict"},
            {"mode": "codex_cli"},
            422,
        ),
    ],
)
def test_4636_saved_artifact_provenance_uses_current_authored_selection(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
    monkeypatch: pytest.MonkeyPatch,
    saved_inline: dict,
    submitted_runtime: dict | None,
    current_snapshot_runtime: dict | None,
    expected_status: int,
) -> None:
    test_client, service, _user = client
    monkeypatch.setattr(settings.temporal_dashboard, "actions_enabled", True)
    test_client.app.dependency_overrides[get_async_session] = _empty_session_override
    record = _build_execution_record(has_workflow_input_snapshot=False)
    record.parameters = {"workflow": {"instructions": "Work", "runtime": saved_inline}}
    record.input_ref = "art-saved-4636"
    if current_snapshot_runtime is not None:
        record.memo = {"task_input_snapshot_ref": "art-current-4636"}
    service.describe_execution.return_value = record
    service.update_execution.return_value = {
        "workflow_id": record.workflow_id,
        "accepted": True,
        "applied": "immediate",
        "message": "ok",
    }

    async def read_artifact(*, artifact_id: str, **kwargs):
        runtime = (
            current_snapshot_runtime
            if artifact_id == "art-current-4636"
            else {"modelTier": 2, "tierFallback": "strict"}
        )
        return (
            SimpleNamespace(),
            json.dumps(
                {"workflow": {"instructions": "Saved #4636", "runtime": runtime}}
            ).encode(),
        )

    artifact_service = SimpleNamespace(read=AsyncMock(side_effect=read_artifact))
    monkeypatch.setattr(
        "api_service.api.routers.executions.get_temporal_artifact_service",
        _caller_owned_artifact_factory(artifact_service),
    )
    monkeypatch.setattr(
        "api_service.api.routers.executions._persist_original_workflow_input_snapshot_from_parameters",
        AsyncMock(return_value=""),
    )
    payload = {"updateName": "RequestRerun"}
    if submitted_runtime is not None:
        payload["parametersPatch"] = {
            "workflow": {"instructions": "Unrelated edit", "runtime": submitted_runtime}
        }
    else:
        # A newly supplied copy cannot revive superseded strict artifact intent.
        payload["inputArtifactRef"] = "art-new-4636"
    response = test_client.post(
        f"/api/executions/{record.workflow_id}/update", json=payload
    )
    assert response.status_code == expected_status, response.json()
    if expected_status == 200:
        service.update_execution.assert_awaited_once()
    else:
        service.update_execution.assert_not_awaited()


def test_4636_execution_update_replaces_unavailable_input_artifact(
    client: tuple[TestClient, AsyncMock, SimpleNamespace],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    test_client, service, _user = client
    monkeypatch.setattr(settings.temporal_dashboard, "actions_enabled", True)
    test_client.app.dependency_overrides[get_async_session] = _empty_session_override
    record = _build_execution_record(has_workflow_input_snapshot=False)
    record.parameters = {"workflow": {"instructions": "Saved work"}}
    record.input_ref = "art-old-missing"
    service.describe_execution.return_value = record
    service.update_execution.return_value = {
        "workflow_id": record.workflow_id,
        "accepted": True,
        "applied": "immediate",
        "message": "ok",
    }

    async def read_artifact(*, artifact_id: str, **kwargs):
        if artifact_id == "art-old-missing":
            raise FileNotFoundError("old artifact is unavailable")
        assert artifact_id == "art-new-replacement"
        return (
            SimpleNamespace(),
            json.dumps(
                {
                    "workflow": {
                        "instructions": "Replacement",
                        "runtime": {"modelTier": 1},
                    }
                }
            ).encode(),
        )

    artifact_service = SimpleNamespace(read=AsyncMock(side_effect=read_artifact))
    monkeypatch.setattr(
        "api_service.api.routers.executions.get_temporal_artifact_service",
        _caller_owned_artifact_factory(artifact_service),
    )
    monkeypatch.setattr(
        "api_service.api.routers.executions._persist_original_workflow_input_snapshot_from_parameters",
        AsyncMock(return_value=""),
    )
    response = test_client.post(
        f"/api/executions/{record.workflow_id}/update",
        json={"updateName": "RequestRerun", "inputArtifactRef": "art-new-replacement"},
    )
    assert response.status_code == 200, response.json()
    service.update_execution.assert_awaited_once()
    assert (
        service.update_execution.await_args.kwargs["input_artifact_ref"]
        == "art-new-replacement"
    )
    artifact_service.read.assert_awaited_once()


@pytest.mark.parametrize("field", ["branch", "startingBranch"])
def test_create_execution_rejects_structured_repository_with_conflicting_legacy_branch(
    client, field
):
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()
    response = test_client.post(
        "/api/executions",
        json={
            "type": "workflow",
            "payload": {
                "repository": {
                    "provider": "git",
                    "connectionRef": "repository-connection:git-default",
                    "repository": {"name": "Moon/Mind"},
                    "branch": {"name": "main"},
                },
                "workflow": {
                    "instructions": "Keep the admitted branch.",
                    field: "other",
                },
            },
        },
    )
    assert response.status_code == 422
    assert f"workflow.{field}" in response.json()["detail"]["message"]
    service.create_execution.assert_not_awaited()


# ---------------------------------------------------------------------------
# MoonLadderStudios/MoonMind#4640 — recorded Provider Profile list contract.
# ---------------------------------------------------------------------------

_PROVIDER_PROFILE_TEXT_TYPE = int(IndexedValueType.INDEXED_VALUE_TYPE_TEXT)


def _provider_profile_temporal_client(
    *, workflows: list[object] | None = None, counts: list[int] | None = None,
    registered: bool = True,
) -> SimpleNamespace:
    class _WorkflowIterator:
        current_page = list(workflows or [])
        next_page_token: bytes | None = None

        async def fetch_next_page(self) -> None:
            return None

    custom_attributes = {
        "mm_target_runtime": SimpleNamespace(type=_TARGET_SEARCH_ATTRIBUTE_TYPE),
    }
    if registered:
        custom_attributes["mm_provider_profile"] = SimpleNamespace(
            type=_PROVIDER_PROFILE_TEXT_TYPE
        )
    count_values = list(counts or [])
    return SimpleNamespace(
        namespace=f"pp-{uuid4().hex}",
        operator_service=SimpleNamespace(
            list_search_attributes=AsyncMock(
                return_value=SimpleNamespace(custom_attributes=custom_attributes)
            )
        ),
        count_workflows=AsyncMock(
            side_effect=lambda **_: SimpleNamespace(
                count=count_values.pop(0) if count_values else 0
            )
        ),
        list_workflows=Mock(return_value=_WorkflowIterator()),
    )


def _provider_profile_app(temporal_client: SimpleNamespace) -> FastAPI:
    app = FastAPI()
    app.include_router(router)
    service = AsyncMock()
    app.dependency_overrides[_get_service] = lambda: service
    app.dependency_overrides[get_async_session] = _empty_session_override
    _override_user_dependencies(app, is_superuser=False)
    app.dependency_overrides[get_temporal_client] = lambda: temporal_client
    return app


@pytest.mark.parametrize(
    "serializer", [_serialize_execution, _serialize_execution_list_item]
)
@pytest.mark.parametrize(
    ("finish_mode", "step_type", "expected"),
    [
        ("review_only", "tool", False),
        ("merge", "tool", True),
        ("fix_only", "tool", True),
        ("review_only", "agent", True),
    ],
)
def test_execution_reports_whether_its_graph_requires_an_agent(
    serializer, finish_mode, step_type, expected
) -> None:
    record = _build_execution_record()
    record.parameters = {
        "targetRuntime": "omnigent",
        "profileId": "opencode-go-default",
        "workflow": {
            "steps": [
                {
                    "type": step_type,
                    "tool": {"id": "github.resolve_pull_request_target"},
                }
            ],
            "publish": {
                "mode": "none",
                "mergeAutomation": {
                    "enabled": True,
                    "finishMode": finish_mode,
                },
            },
        },
    }
    payload = serializer(record).model_dump(by_alias=True, mode="json")
    assert payload.get("agentRequired") is expected
    # Presentation must not rewrite the admitted profile or its provenance.
    assert record.parameters["profileId"] == "opencode-go-default"


@pytest.mark.parametrize(
    "serializer", [_serialize_execution, _serialize_execution_list_item]
)
@pytest.mark.parametrize("workflow", [None, {"runtime": {"mode": "omnigent"}}])
def test_missing_workflow_graph_does_not_claim_native_execution(
    serializer, workflow
) -> None:
    record = _build_execution_record()
    record.parameters = {
        "targetRuntime": "omnigent",
        "profileId": "opencode-go-default",
    }
    if workflow:
        record.parameters["workflow"] = workflow
    assert serializer(record).model_dump(by_alias=True).get("agentRequired") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("live_available", [True, False])
@pytest.mark.parametrize("generic_reason", [None, "external_completion"])
@pytest.mark.parametrize(
    "preserve_reason", [None, "operator_paused", "terminal", "provider_profile_slot"]
)
async def test_live_external_review_wait_explains_provider_and_preserves_other_states(
    monkeypatch, preserve_reason, live_available, generic_reason
) -> None:
    record = _build_execution_record(state=MoonMindWorkflowState.AWAITING_EXTERNAL)
    record.memo["summary"] = "Waiting for PR merge automation."
    record.waiting_reason = (
        preserve_reason or generic_reason or "Waiting for PR merge automation."
    )
    record.paused = preserve_reason == "operator_paused"
    if preserve_reason == "terminal":
        record.state = MoonMindWorkflowState.COMPLETED
        record.close_status = TemporalExecutionCloseStatus.COMPLETED
    record.memo["merge_automation"] = {
        "enabled": True,
        "childWorkflowId": "merge-automation:parent",
        "finishMode": "review_only",
        "status": "awaiting_child",
    }
    live = {
        "status": "waiting",
        "finishMode": "review_only",
        "prNumber": 4934,
        "reviewLoop": {
            "activeRequest": {
                "provider": "codex",
                "requestCommentId": 123,
                "headSha": "current-head",
                "requestedAt": "2026-10-22T06:20:40Z",
            }
        },
    }
    monkeypatch.setattr(
        executions_module,
        "_query_workflow_for_detail",
        (
            AsyncMock(return_value=live)
            if live_available
            else AsyncMock(side_effect=TimeoutError)
        ),
    )
    original = _serialize_execution(record)
    result = await executions_module._enrich_execution_merge_automation(
        original,
        temporal_client=Mock(),
    )
    if live_available:
        assert (
            result.merge_automation.review_loop.active_request["requestCommentId"]
            == 123
        )
    if preserve_reason or not live_available:
        assert result.summary == original.summary
        assert result.waiting_reason == original.waiting_reason
    else:
        assert result.summary == "Waiting for Codex review of PR #4934."
        assert result.waiting_reason == result.summary
        assert result.state == "awaiting_external"


def test_list_row_exposes_recorded_provider_profile_summary_4640() -> None:
    record = _build_execution_record()
    record.parameters = {
        "targetRuntime": "omnigent",
        "profileId": "acct-primary",
        "agentProfile": {"profileId": "execution-config-1"},
        "credentialRef": "secret://do-not-leak",
    }
    record.memo["providerProfile"] = {
        "selectionState": "recorded",
        "profiles": [
            {"id": "acct-primary", "label": "OpenAI · Primary", "harness": "codex"},
            {"id": "acct-review"},
        ],
        "profileCount": 3,
    }

    payload = _serialize_execution_list_item(record).model_dump(
        by_alias=True, mode="json"
    )

    assert payload["providerProfile"] == {
        "selectionState": "recorded",
        "profiles": [
            {"id": "acct-primary", "label": "OpenAI · Primary", "harness": "codex"},
            {"id": "acct-review", "label": None, "harness": None},
        ],
        "profileCount": 3,
    }
    serialized = json.dumps(payload)
    assert "execution-config-1" not in serialized
    assert "secret://" not in serialized


def test_list_row_reports_not_recorded_for_historical_rows_4640() -> None:
    record = _build_execution_record()
    record.parameters = {"targetRuntime": "codex_cli", "model": "gpt-5"}

    payload = _serialize_execution_list_item(record).model_dump(
        by_alias=True, mode="json"
    )

    assert payload["providerProfile"] == {
        "selectionState": "not_recorded",
        "profiles": [],
        "profileCount": 0,
    }


@pytest.mark.parametrize(
    "memo",
    [
        {},
        {"providerProfile": None},
        {
            "providerProfile": {
                "selectionState": "recorded",
                "profiles": [],
                "profileCount": 1,
            }
        },
    ],
)
def test_list_row_reports_unavailable_for_indexed_but_unusable_projection(memo) -> None:
    record = _build_execution_record()
    record.memo = memo
    record.search_attributes["mm_provider_profile"] = "ppstrecorded"

    payload = _serialize_execution_list_item(record).model_dump(
        by_alias=True, mode="json"
    )

    assert payload["providerProfile"] is None


def test_list_query_applies_provider_profile_membership_before_pagination_4640() -> None:
    from moonmind.workflows.executions.provider_profile_projection import (
        provider_profile_id_token,
    )

    temporal_client = _provider_profile_temporal_client()
    with TestClient(_provider_profile_app(temporal_client)) as test_client:
        response = test_client.get(
            "/api/executions",
            params=[
                ("source", "temporal"),
                ("stateIn", "executing"),
                ("providerProfileIn", "profile-a,profile-b"),
                ("providerProfileIn", "profile-a"),
                ("providerProfileStateIn", "pending,not_recorded"),
                ("providerProfileNotIn", "profile-c"),
                ("providerProfileStateNotIn", "not_applicable"),
            ],
        )

    assert response.status_code == 200
    query = temporal_client.list_workflows.call_args.kwargs["query"]
    token_a = provider_profile_id_token("profile-a")
    token_b = provider_profile_id_token("profile-b")
    token_c = provider_profile_id_token("profile-c")
    assert (
        f'(mm_provider_profile="{token_a}" OR mm_provider_profile="{token_b}"'
        ' OR mm_provider_profile="ppstpending" OR mm_provider_profile IS NULL)'
    ) in query
    assert f'(mm_provider_profile IS NULL OR mm_provider_profile!="{token_c}")' in query
    assert (
        '(mm_provider_profile IS NULL OR mm_provider_profile!="ppstnotapplicable")'
    ) in query
    assert 'mm_state="executing"' in query
    # Stable IDs only: neither raw IDs nor runtime identifiers reach Visibility.
    assert "profile-a" not in query
    assert "mm_target_runtime" not in query


@pytest.mark.parametrize(
    ("blank", "expected"),
    [
        (
            "true",
            '(mm_provider_profile="ppstpending" OR mm_provider_profile IS NULL'
            ' OR mm_provider_profile="ppstnotapplicable")',
        ),
        ("false", 'mm_provider_profile="ppstrecorded"'),
    ],
)
def test_list_query_provider_profile_blank_shortcut_4640(blank, expected) -> None:
    temporal_client = _provider_profile_temporal_client()
    with TestClient(_provider_profile_app(temporal_client)) as test_client:
        response = test_client.get(
            "/api/executions",
            params={"source": "temporal", "providerProfileBlank": blank},
        )

    assert response.status_code == 200
    assert expected in temporal_client.list_workflows.call_args.kwargs["query"]


def test_list_query_excluding_not_recorded_requires_recorded_projection_4640() -> None:
    temporal_client = _provider_profile_temporal_client()
    with TestClient(_provider_profile_app(temporal_client)) as test_client:
        response = test_client.get(
            "/api/executions",
            params={"source": "temporal", "providerProfileStateNotIn": "not_recorded"},
        )

    assert response.status_code == 200
    assert "mm_provider_profile IS NOT NULL" in (
        temporal_client.list_workflows.call_args.kwargs["query"]
    )


@pytest.mark.parametrize(
    "params",
    [
        {"providerProfileIn": "profile-a", "providerProfileNotIn": "profile-a"},
        {"providerProfileStateIn": "pending", "providerProfileStateNotIn": "pending"},
        {"providerProfileStateIn": "recorded"},
        {"providerProfileStateIn": "unknown"},
        {"providerProfileBlank": "true", "providerProfileIn": "profile-a"},
        {"providerProfileBlank": "maybe"},
        {"providerProfileIdIn": "a,b", "providerProfileIdNotIn": "a,b"},
        {"providerProfileIdIn": "same", "providerProfileNotIn": "same"},
        {"providerProfileBlank": "true", "providerProfileIdIn": "known"},
    ],
)
def test_list_query_rejects_invalid_provider_profile_filters_4640(params) -> None:
    temporal_client = _provider_profile_temporal_client()
    with TestClient(_provider_profile_app(temporal_client)) as test_client:
        response = test_client.get(
            "/api/executions", params={"source": "temporal", **params}
        )

    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "invalid_execution_query"
    temporal_client.list_workflows.assert_not_called()


@pytest.mark.parametrize("alias", ["providerProfileIn", "providerProfileIdIn"])
def test_list_query_reports_unavailable_provider_profile_projection_4640(alias) -> None:
    temporal_client = _provider_profile_temporal_client(registered=False)
    with TestClient(_provider_profile_app(temporal_client)) as test_client:
        response = test_client.get(
            "/api/executions",
            params={"source": "temporal", alias: "profile-a"},
        )

    assert response.status_code == 200
    body = response.json()
    assert body["items"] == []
    assert body["degradedCount"] is True
    temporal_client.list_workflows.assert_not_called()


def test_provider_profile_facet_counts_recorded_ids_and_states_4640() -> None:
    from moonmind.workflows.executions.provider_profile_projection import (
        provider_profile_id_token,
    )

    def _workflow(memo: dict) -> SimpleNamespace:
        async def _memo():
            return memo

        return SimpleNamespace(search_attributes={}, memo=_memo)

    workflows = [
        _workflow(
            {
                "providerProfile": {
                    "selectionState": "recorded",
                    "profiles": [
                        {"id": "acct-1", "label": "Work"},
                        {"id": "acct-2", "label": "Work"},
                    ],
                    "profileCount": 2,
                }
            }
        ),
        _workflow(
            {
                "providerProfile": {
                    "selectionState": "recorded",
                    "profiles": [{"id": "acct-retired"}],
                    "profileCount": 1,
                }
            }
        ),
        _workflow({"title": "historical"}),
    ]
    # acct-1, acct-2, acct-retired, then pending, not_recorded, not_applicable.
    temporal_client = _provider_profile_temporal_client(
        workflows=workflows, counts=[5, 3, 1, 2, 4, 0]
    )
    with TestClient(_provider_profile_app(temporal_client)) as test_client:
        response = test_client.get(
            "/api/executions/facets",
            params={
                "source": "temporal",
                "facet": "providerProfile",
                "stateIn": "executing",
                "providerProfileIn": "acct-1",
                "providerProfileIdIn": "exact,include",
                "providerProfileIdNotIn": "exact,exclude",
                "providerProfileStateIn": "pending",
            },
        )

    assert response.status_code == 200
    base_query = temporal_client.list_workflows.call_args.kwargs["query"]
    assert 'mm_state="executing"' in base_query
    assert "mm_provider_profile" not in base_query
    body = response.json()
    assert body["facet"] == "providerProfile"
    assert body["items"] == [
        {"value": "acct-1", "label": "Work", "count": 5},
        {"value": "acct-2", "label": "Work", "count": 3},
        {"value": "acct-retired", "label": "acct-retired", "count": 1},
    ]
    assert body["stateItems"] == [
        {"value": "pending", "label": "Pending selection", "count": 2},
        {"value": "not_recorded", "label": "Not recorded", "count": 4},
        {"value": "not_applicable", "label": "Not applicable", "count": 0},
    ]
    assert body["blankCount"] == 6
    assert body["source"] == "authoritative"
    count_queries = [
        call.kwargs["query"] for call in temporal_client.count_workflows.call_args_list
    ]
    assert count_queries[0].endswith(
        f'mm_provider_profile="{provider_profile_id_token("acct-1")}"'
    )
    assert count_queries[4].endswith("mm_provider_profile IS NULL")


def test_provider_profile_facet_degrades_when_projection_unregistered_4640() -> None:
    temporal_client = _provider_profile_temporal_client(registered=False)
    with TestClient(_provider_profile_app(temporal_client)) as test_client:
        response = test_client.get(
            "/api/executions/facets",
            params={"source": "temporal", "facet": "providerProfile"},
        )

    assert response.status_code == 200
    body = response.json()
    assert body["source"] == "current_page_fallback"
    assert body["items"] == []
    assert body["blankCount"] is None


@pytest.mark.parametrize("profile_count,page_size", [(9, 100), (5, 2)])
def test_provider_profile_facets_preserve_all_associations_across_pages_4640(
    profile_count, page_size
) -> None:
    from moonmind.workflows.executions.provider_profile_projection import (
        build_provider_profile_projection,
    )

    labels = {
        f"acct-{index}": f"Recorded name {index}" for index in range(profile_count)
    }
    projection, _ = build_provider_profile_projection(
        {
            "task": {
                "steps": [
                    {"runtime": {"providerProfileRef": profile_id}}
                    for profile_id in labels
                ]
            }
        },
        labels=labels,
    )
    workflow = SimpleNamespace(
        memo=AsyncMock(return_value={"providerProfile": projection})
    )
    temporal_client = _provider_profile_temporal_client(workflows=[workflow])
    received = []
    token = None
    with TestClient(_provider_profile_app(temporal_client)) as test_client:
        for _ in range(profile_count + 1):
            params = {
                "source": "temporal",
                "facet": "providerProfile",
                "pageSize": page_size,
            }
            if token:
                params["nextPageToken"] = token
            response = test_client.get("/api/executions/facets", params=params)
            assert response.status_code == 200, response.text
            body = response.json()
            assert len(body["items"]) <= page_size
            received.extend((item["value"], item["label"]) for item in body["items"])
            token = body["nextPageToken"]
            assert body["truncated"] is bool(token)
            if not token:
                break
        else:
            pytest.fail("Provider Profile facet pagination did not finish")
    assert received == list(labels.items())
    assert len(received) == len(set(received))


def test_provider_profile_facets_report_old_incomplete_projection_4640() -> None:
    workflow = SimpleNamespace(
        memo=AsyncMock(
            return_value={
                "providerProfile": {
                    "selectionState": "recorded",
                    "profiles": [{"id": "known"}],
                    "profileCount": 2,
                }
            }
        )
    )
    temporal_client = _provider_profile_temporal_client(workflows=[workflow])
    with TestClient(_provider_profile_app(temporal_client)) as test_client:
        response = test_client.get(
            "/api/executions/facets",
            params={
                "source": "temporal",
                "facet": "providerProfile",
            },
        )
    assert response.status_code == 200
    assert response.json()["truncated"] is True
    assert response.json()["items"][0]["value"] == "known"


@pytest.mark.parametrize(
    "memo",
    [
        {},
        {"providerProfile": None},
        {
            "providerProfile": {
                "selectionState": "recorded",
                "profiles": [],
                "profileCount": 0,
            }
        },
        {
            "providerProfile": {
                "selectionState": "invalid",
                "profiles": [{"id": "known"}],
                "profileCount": 1,
            }
        },
        {
            "providerProfile": {
                "selectionState": "recorded",
                "profiles": [{"id": "known"}, {}],
                "profileCount": 2,
            }
        },
        {
            "providerProfile": {
                "selectionState": "recorded",
                "profiles": [{"id": "known"}],
                "profileCount": None,
            }
        },
    ],
)
def test_provider_profile_facets_keep_malformed_coverage_incomplete_across_pages(
    memo,
) -> None:
    first = SimpleNamespace(
        memo=AsyncMock(return_value=memo),
        search_attributes={"mm_provider_profile": ["ppstrecorded"]},
    )
    last = SimpleNamespace(
        memo=AsyncMock(
            return_value={
                "providerProfile": {
                    "selectionState": "recorded",
                    "profiles": [{"id": "last"}],
                    "profileCount": 1,
                }
            }
        )
    )
    temporal_client = _provider_profile_temporal_client()
    temporal_client.list_workflows.side_effect = lambda **kwargs: SimpleNamespace(
        current_page=[last] if kwargs["next_page_token"] else [first],
        next_page_token=None if kwargs["next_page_token"] else b"last-page",
        fetch_next_page=AsyncMock(),
    )
    with TestClient(_provider_profile_app(temporal_client)) as test_client:
        params = {"source": "temporal", "facet": "providerProfile", "pageSize": 1}
        response = test_client.get("/api/executions/facets", params=params)
        assert response.status_code == 200, response.text
        first_body = response.json()
        assert first_body["truncated"] is True
        if (memo.get("providerProfile") or {}).get("profiles"):
            assert [item["value"] for item in first_body["items"]] == ["known"]
        params["nextPageToken"] = first_body["nextPageToken"]
        response = test_client.get("/api/executions/facets", params=params)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["truncated"] is True
        assert body["nextPageToken"] is None
        assert [item["value"] for item in body["items"]] == ["last"]
        assert [item["value"] for item in body["stateItems"]] == [
            "pending",
            "not_recorded",
            "not_applicable",
        ]


@pytest.mark.parametrize(
    "profile_id", ["account,primary", '["account","primary"]', 'a"b\\c', "配置,工作"]
)
def test_provider_profile_exact_id_parameters_preserve_delimiters_4640(
    profile_id,
) -> None:
    from moonmind.workflows.executions.provider_profile_projection import (
        provider_profile_id_token,
    )

    temporal_client = _provider_profile_temporal_client()
    with TestClient(_provider_profile_app(temporal_client)) as test_client:
        response = test_client.get(
            "/api/executions",
            params=[
                ("source", "temporal"),
                ("providerProfileIdIn", profile_id),
                ("providerProfileIdIn", "other"),
                ("providerProfileIdIn", profile_id),
                ("providerProfileIdNotIn", "excluded,profile"),
                ("providerProfileIn", "legacy-a,legacy-b"),
            ],
        )
    assert response.status_code == 200, response.text
    query = temporal_client.list_workflows.call_args.kwargs["query"]
    assert (
        query.count(f'mm_provider_profile="{provider_profile_id_token(profile_id)}"')
        == 1
    )
    assert (
        f'mm_provider_profile!="{provider_profile_id_token("excluded,profile")}"'
        in query
    )
    assert provider_profile_id_token("other") in query
    assert provider_profile_id_token("legacy-a") in query
    assert provider_profile_id_token("legacy-b") in query


def test_provider_profile_facets_deduplicate_across_visibility_pages_4640() -> None:
    def workflow(*ids, incomplete=False):
        return SimpleNamespace(
            memo=AsyncMock(
                return_value={
                    "providerProfile": {
                        "selectionState": "recorded",
                        "profiles": [{"id": value} for value in ids],
                        "profileCount": len(ids) + int(incomplete),
                    }
                }
            )
        )

    pages = {
        None: ([workflow("shared", "first", "overflow", incomplete=True)], b"second"),
        b"second": ([workflow("shared", "last")], b"third"),
        b"third": ([workflow("shared")], None),
    }
    temporal_client = _provider_profile_temporal_client()

    def page(**kwargs):
        workflows, continuation = pages[kwargs["next_page_token"]]
        return SimpleNamespace(
            current_page=workflows,
            next_page_token=continuation,
            fetch_next_page=AsyncMock(),
        )

    temporal_client.list_workflows.side_effect = page
    received = []
    token = None
    with TestClient(_provider_profile_app(temporal_client)) as test_client:
        for _ in range(10):
            params = {"source": "temporal", "facet": "providerProfile", "pageSize": 2}
            if token:
                params["nextPageToken"] = token
            response = test_client.get("/api/executions/facets", params=params)
            assert response.status_code == 200, response.text
            body = response.json()
            received.extend(item["value"] for item in body["items"])
            assert (
                body["truncated"] is True
            )  # earlier historical coverage is incomplete
            token = body["nextPageToken"]
            if not token:
                break
        else:
            pytest.fail("Provider Profile facet pagination did not finish")
    assert received == ["shared", "first", "overflow", "last"]


def _assessment_project_snapshot(**configuration: Any) -> dict[str, Any]:
    from moonmind.security.assessment_projects import resolve_assessment_project

    document = {"projects": [{
        "id": "shop", "name": "Shop", "purpose": "Checkout comparison",
        "boundaries": "Payment provider excluded", "environments": [{
            "id": "staging", "name": "Staging", "assets": ["checkout"],
            "originCandidates": ["https://staging.example.com"],
            **configuration,
        }],
    }]}
    return resolve_assessment_project(
        document, project_id="shop", environment_id="staging", version=7,
    ).model_dump(mode="json", by_alias=True)


@pytest.mark.parametrize("serialized", [False, True])
@pytest.mark.parametrize("input_shape", ["tool", "args", "skill", "workflow_inputs"])
def test_assessment_project_create_freezes_context_before_tool_validation(
    client, monkeypatch, serialized, input_shape,
):
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()
    snapshot = _assessment_project_snapshot()
    workflow = {"instructions": "Compare the checkout evidence.",
        "runtime": {"mode": "codex"}, "tool": {"name": "security.assess", "inputs": {
            "scope": {"assets": ["explicit"], "exclusions": []}, "tools": [],
            "reviewRef": "art_review",
        }}}
    if input_shape == "skill":
        workflow["skill"] = workflow.pop("tool")
    elif input_shape == "args":
        workflow["tool"]["args"] = workflow["tool"].pop("inputs")
    elif input_shape == "workflow_inputs":
        workflow["inputs"] = workflow["tool"].pop("inputs")
    parameters = {"assessmentProject": snapshot, "workflow": workflow}
    submitted = ({"workflowType": "MoonMind.UserWorkflow", "initialParameters": parameters}
        if serialized else {"type": "workflow", "payload": parameters})
    validated = []

    async def validate_inputs(*, initial_parameters, **_kwargs):
        from moonmind.security.assessments import AssessmentRequest

        validated.append(copy.deepcopy(initial_parameters))
        task = initial_parameters["workflow"]
        AssessmentRequest.model_validate((task.get("tool") or task["skill"])["inputs"])
        return SimpleNamespace(valid=True, parameters=initial_parameters)

    monkeypatch.setattr(executions_module, "validate_skill_step_inputs", validate_inputs)
    response = test_client.post("/api/executions", json=submitted)
    assert response.status_code == 201, response.text
    admitted = service.create_execution.await_args.kwargs["initial_parameters"]
    assert admitted["assessmentProject"] == snapshot
    assert "assessmentScope" not in admitted
    assert validated
    for value in validated:
        task = value["workflow"]
        inputs = (task.get("tool") or task["skill"])["inputs"]
        assert inputs["assessmentProject"] == snapshot
        assert inputs["scope"] == {"assets": ["explicit"], "exclusions": []}
        assert inputs["tools"] == []
        assert inputs["credentialRefs"] == inputs["networkRefs"] == []
        assert inputs["budget"]["maxSeconds"] == 120


def test_security_plan_admission_gives_plan_steps_the_snapshot_without_authority(
    client, monkeypatch,
):
    """#5431: a security plan reads the saved environment and holds no grant."""
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()
    snapshot = _assessment_project_snapshot()
    standards = [{"id": "owasp-asvs-l1", "edition": "5.0.0"}]
    plan_inputs = {"subjectType": "application", "standards": standards}
    runtime = {"mode": "codex"}
    workflow = {
        "instructions": "Security plan for the shop application.",
        "runtime": runtime,
        "publish": {"mode": "none"},
        "steps": [
            {"id": "context", "type": "tool", "tool": {"id": "security.plan",
                "inputs": {"phase": "context", **plan_inputs}}},
            {"id": "plan", "type": "skill", "repositoryOperation": "read",
                "skill": {"id": "security-review", "args": {"mode": "plan",
                    "securityPlanDraftPath": "artifacts/security-plan/draft.json"}}},
            {"id": "retain", "type": "tool", "tool": {"id": "security.plan",
                "inputs": {"phase": "retain", **plan_inputs}}},
        ],
    }
    parameters = {
        "assessmentProject": snapshot,
        "workflow": workflow,
        "repository": "MoonLadderStudios/shop",
    }

    async def validate_inputs(*, initial_parameters, **_kwargs):
        return SimpleNamespace(valid=True, parameters=initial_parameters)

    monkeypatch.setattr(executions_module, "validate_skill_step_inputs", validate_inputs)
    response = test_client.post(
        "/api/executions", json={"type": "workflow", "payload": parameters}
    )
    assert response.status_code == 201, response.text
    admitted = service.create_execution.await_args.kwargs["initial_parameters"]
    assert admitted["assessmentProject"] == snapshot
    assert "assessmentScope" not in admitted
    task = admitted["workflow"]
    for index, phase in ((0, "context"), (2, "retain")):
        inputs = task["steps"][index]["tool"]["inputs"]
        assert inputs == {"phase": phase, **plan_inputs, "assessmentProject": snapshot}
    planning = task["steps"][1]
    assert "assessmentProject" not in json.dumps(planning)
    # Admission canonicalizes Skill args as inputs; the declared draft survives.
    assert planning["skill"]["inputs"]["securityPlanDraftPath"] == (
        "artifacts/security-plan/draft.json"
    )
    # Explicit choices survive admission unchanged.
    assert task["runtime"]["mode"] == "codex_cli"  # canonical alias of the choice
    assert task["publish"]["mode"] == "none"
    assert admitted["repository"] == "MoonLadderStudios/shop"


def test_assessment_project_original_snapshot_round_trip_and_clear():
    from moonmind.workflows.executions.execution_contract import (
        original_task_snapshot_parameters,
    )

    snapshot = _assessment_project_snapshot()
    for selected in (snapshot, None):
        parameters = {"assessmentProject": selected,
            "workflow": {"instructions": "Compare checkout."}}
        source, workflow = executions_module._snapshot_source_payload_from_parameters(parameters)
        retained = _build_original_workflow_input_snapshot_payload(
            source_kind="edit", payload=source, task_payload=workflow,
        )
        assert "assessmentProject" in retained["draft"]
        assert retained["draft"]["assessmentProject"] == selected
        restored, _workflow = executions_module._snapshot_workflow_from_artifact_payload(retained)
        assert restored["assessmentProject"] == selected
        assert original_task_snapshot_parameters(retained)["assessmentProject"] == selected


@pytest.mark.parametrize("serialized", [False, True])
def test_assessment_project_create_rejects_malformed_snapshot(client, serialized):
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()
    parameters = {"assessmentProject": {"projectId": "shop"},
        "workflow": {"instructions": "Compare", "runtime": {"mode": "codex"}}}
    submitted = ({"workflowType": "MoonMind.UserWorkflow", "initialParameters": parameters}
        if serialized else {"type": "workflow", "payload": parameters})
    response = test_client.post("/api/executions", json=submitted)
    assert response.status_code == 422, response.text
    assert response.json()["detail"]["code"] == "invalid_assessment_project"
    service.create_execution.assert_not_awaited()


@pytest.mark.parametrize("serialized", [False, True])
def test_assessment_project_idempotent_create_returns_before_reference_checks(
    client, monkeypatch, serialized,
):
    test_client, service, _user = client
    admission = OperatorAdmission(via="loopback")
    test_client.app.dependency_overrides[get_instance_access_optional] = lambda: admission
    accepted = _build_execution_record()
    service.find_create_execution.return_value = accepted
    service.ensure_create_started.return_value = accepted
    validate = AsyncMock(side_effect=AssertionError("Accepted Create must not recheck references"))
    monkeypatch.setattr(executions_module, "_validate_assessment_project_parameter", validate)
    monkeypatch.setattr(executions_module, "get_temporal_artifact_service",
        Mock(side_effect=AssertionError("Accepted Create must not reread input artifacts")))
    parameters = {"assessmentProject": _assessment_project_snapshot(artifactRefs=["art_deleted"]),
        "workflow": {"instructions": "Compare", "runtime": {"mode": "codex"}}}
    submitted = ({"workflowType": "MoonMind.UserWorkflow", "idempotencyKey": "project-retry",
        "inputArtifactRef": "art_removed_input", "initialParameters": parameters}
        if serialized else {"type": "workflow", "payload": {**parameters,
            "inputArtifactRef": "art_removed_input", "idempotencyKey": "project-retry"}})
    response = test_client.post("/api/executions", json=submitted)
    assert response.status_code == 201, response.text
    assert response.json()["workflowId"] == accepted.workflow_id
    validate.assert_not_awaited()
    service.create_execution.assert_not_awaited()


@pytest.mark.parametrize("operation", ["create", "serialized", "RequestRerun", "rerun"])
def test_assessment_project_rechecks_missing_references_at_execution_boundary(
    client, monkeypatch, operation,
):
    test_client, service, _user = client
    monkeypatch.setattr(settings.temporal_dashboard, "actions_enabled", True)
    record = _build_execution_record(has_workflow_input_snapshot=False)
    record.parameters = {"assessmentProject": _assessment_project_snapshot(credentialRefs=["db://missing"]),
        "workflow": {"instructions": "Compare", "runtime": {"mode": "codex"}}}
    service.describe_execution.return_value = record
    service.create_execution.return_value = record
    service._full_rerun_parameters = Mock(side_effect=TemporalExecutionService._full_rerun_parameters)
    session = SimpleNamespace(get=AsyncMock(return_value=record))
    test_client.app.dependency_overrides[get_async_session] = lambda: session
    from api_service.services.secrets import SecretsService
    current_reference = AsyncMock(return_value={"valid": False})
    monkeypatch.setattr(SecretsService, "validate_secret_ref", current_reference)
    if operation == "create":
        path, body = "/api/executions", {"type": "workflow", "payload": record.parameters}
    elif operation == "serialized":
        path, body = "/api/executions", {"workflowType": "MoonMind.UserWorkflow", "initialParameters": record.parameters}
    elif operation == "rerun":
        path, body = f"/api/executions/{record.workflow_id}/rerun", None
    else:
        path, body = f"/api/executions/{record.workflow_id}/update", {"updateName": operation}
    response = test_client.post(path, json=body)
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "assessment_project_setup_gaps"
    assert response.json()["detail"]["gaps"][0]["field"] == "credentialRefs[0]"
    assert "db://missing" not in response.text
    current_reference.assert_awaited_once_with(session, "missing")
    service.create_execution.assert_not_awaited()
    service.update_execution.assert_not_awaited()


@pytest.mark.parametrize("update_name", ["RequestRerun"])
@pytest.mark.parametrize("clear", [False, True])
def test_assessment_project_edit_retains_snapshot_or_explicitly_clears(
    client, monkeypatch, update_name, clear,
):
    test_client, service, _user = client
    monkeypatch.setattr(settings.temporal_dashboard, "actions_enabled", True)
    snapshot = _assessment_project_snapshot()
    record = _build_execution_record(has_workflow_input_snapshot=False)
    record.parameters = {"assessmentProject": snapshot,
        "workflow": {"instructions": "Compare", "runtime": {"mode": "codex"}}}
    service.describe_execution.return_value = record
    service.update_execution.return_value = {"workflow_id": record.workflow_id,
        "accepted": True, "applied": "immediate", "message": "ok"}
    monkeypatch.setattr(executions_module, "_persist_original_workflow_input_snapshot_from_parameters", AsyncMock(return_value=""))
    workflow = {"instructions": "Edited wording", "tool": {"name": "security.assess",
        "inputs": {"assessmentProject": snapshot, "scope": {"assets": ["explicit"], "exclusions": []}}}}
    parameters_patch = {"workflow": workflow}
    if clear:
        parameters_patch["assessmentProject"] = None
    response = test_client.post(f"/api/executions/{record.workflow_id}/update",
        json={"updateName": update_name, "parametersPatch": parameters_patch})
    assert response.status_code == 200, response.text
    admitted = service.update_execution.await_args.kwargs["parameters_patch"]
    assert admitted["assessmentProject"] == (None if clear else snapshot)
    inputs = admitted["workflow"]["tool"]["inputs"]
    assert inputs["scope"]["assets"] == ["explicit"]
    if clear:
        assert "assessmentProject" not in inputs
    else:
        assert inputs["assessmentProject"] == snapshot
        assert inputs["budget"]["maxSeconds"] == 120
    assert record.parameters["assessmentProject"] == snapshot


def test_assessment_project_exact_rerun_restores_original_snapshot(client, monkeypatch):
    test_client, service, _user = client
    monkeypatch.setattr(settings.temporal_dashboard, "actions_enabled", True)
    snapshot = _assessment_project_snapshot()
    original = _build_original_workflow_input_snapshot_payload(source_kind="create",
        payload={"assessmentProject": snapshot}, task_payload={"instructions": "Original comparison"})
    record = _build_execution_record()
    record.parameters = {"assessmentProject": _assessment_project_snapshot(assets=["later"]),
        "workflow": {"instructions": "Later projection"}}
    service.describe_execution.return_value = record
    service.update_execution.return_value = {"workflow_id": record.workflow_id,
        "accepted": True, "applied": "immediate", "message": "ok"}
    artifact_service = SimpleNamespace(read=AsyncMock(return_value=(None, json.dumps(original).encode())))
    monkeypatch.setattr(executions_module, "get_temporal_artifact_service", _caller_owned_artifact_factory(artifact_service))
    monkeypatch.setattr(executions_module, "_reuse_original_task_input_snapshot_from_source", AsyncMock(return_value=""))
    response = test_client.post(f"/api/executions/{record.workflow_id}/update", json={"updateName": "RequestRerun"})
    assert response.status_code == 200, response.text
    restored = service.update_execution.await_args.kwargs["parameters_patch"]
    assert restored["assessmentProject"] == snapshot
    assert restored["assessmentProject"]["sourceVersion"] == 7
    assert restored["workflow"]["instructions"] == "Original comparison"
    assert "assessmentScope" not in restored


@pytest.mark.asyncio
async def test_assessment_project_clear_survives_input_artifact_hydration(monkeypatch):
    snapshot = _assessment_project_snapshot()
    artifact_payload = _build_original_workflow_input_snapshot_payload(
        source_kind="create", payload={"assessmentProject": snapshot},
        task_payload={"instructions": "Original", "tool": {"name": "security.assess",
            "inputs": {"assessmentProject": snapshot, "reviewRef": "art_review"}}},
    )
    artifact_service = SimpleNamespace(read=AsyncMock(return_value=(None, json.dumps(artifact_payload).encode())))
    monkeypatch.setattr(executions_module, "get_temporal_artifact_service", _caller_owned_artifact_factory(artifact_service))
    source, workflow = await executions_module._snapshot_source_payload_from_parameters_and_artifact(
        session=None, user=OperatorAdmission(via="loopback"),
        record=SimpleNamespace(input_ref="art_input"),
        parameters={"assessmentProject": None, "workflow": {"instructions": "Edited"}},
        access=access_for_test("operator"),
    )
    assert source["assessmentProject"] is None
    assert "assessmentProject" not in workflow["tool"]["inputs"]
    assert workflow["tool"]["inputs"]["reviewRef"] == "art_review"


@pytest.mark.parametrize("serialized", [False, True])
def test_assessment_project_create_rejects_unbound_nested_metadata(client, serialized):
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()
    workflow = {"instructions": "Compare", "runtime": {"mode": "codex"},
        "tool": {"name": "security.assess", "inputs": {
            "assessmentProject": _assessment_project_snapshot(credentialRefs=["db://missing"]),
            "scope": {"assets": ["checkout"], "exclusions": []},
            "tools": [], "reviewRef": "art_review",
            "budget": {"baseSeconds": 60, "maxSeconds": 120, "progressStallSeconds": 30},
            "credentialRefs": [], "networkRefs": [],
        }}}
    submitted = ({"workflowType": "MoonMind.UserWorkflow", "initialParameters": {"workflow": workflow}}
        if serialized else {"type": "workflow", "payload": {"workflow": workflow}})
    response = test_client.post("/api/executions", json=submitted)
    assert response.status_code == 422, response.text
    assert response.json()["detail"]["code"] == "invalid_assessment_project"
    assert "payload.assessmentProject" in response.json()["detail"]["message"]
    service.create_execution.assert_not_awaited()


@pytest.mark.parametrize("selection", ["absent", "clear", "selected"])
def test_assessment_project_invalid_steps_still_returns_validation_error(client, selection):
    test_client, service, _user = client
    parameters = {"workflow": {"instructions": "Compare", "steps": 5}}
    if selection != "absent":
        parameters["assessmentProject"] = None if selection == "clear" else _assessment_project_snapshot()
    response = test_client.post("/api/executions", json={"type": "workflow", "payload": parameters})
    assert response.status_code == 422, response.text
    service.create_execution.assert_not_awaited()


@pytest.mark.parametrize("serialized", [False, True])
@pytest.mark.parametrize("context", ["matched", "mismatched", "nested_only", "clear", "mismatched_nested"])
def test_assessment_project_artifact_context_matches_reviewed_request(
    client, monkeypatch, serialized, context,
):
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()
    snapshot = _assessment_project_snapshot()
    artifact_snapshot = _assessment_project_snapshot(assets=["different"]) if context == "mismatched" else snapshot
    selected = None if context in {"clear", "nested_only"} else snapshot
    artifact_source = {} if context == "nested_only" else {"assessmentProject": None if context == "clear" else artifact_snapshot}
    artifact_inputs = {"reviewRef": "art_review"}
    if context != "clear":
        artifact_inputs["assessmentProject"] = (
            _assessment_project_snapshot(assets=["nested-other"])
            if context == "mismatched_nested" else artifact_snapshot
        )
    retained = _build_original_workflow_input_snapshot_payload(
        source_kind="create", payload=artifact_source,
        task_payload={"instructions": "Original evidence comparison", "tool": {
            "name": "security.assess", "inputs": artifact_inputs}},
    )
    before = copy.deepcopy(retained)
    artifact_service = SimpleNamespace(read=AsyncMock(return_value=(None, json.dumps(retained).encode())))
    monkeypatch.setattr(executions_module, "get_temporal_artifact_service", _caller_owned_artifact_factory(artifact_service))
    monkeypatch.setattr(executions_module, "_persist_original_workflow_input_snapshot_from_parameters", AsyncMock(return_value=""))
    parameters = {"workflow": {"instructions": "Original evidence comparison", "runtime": {"mode": "codex"}}}
    if context != "nested_only":
        parameters["assessmentProject"] = selected
    submitted = ({"workflowType": "MoonMind.UserWorkflow", "inputArtifactRef": "art_input", "initialParameters": parameters}
        if serialized else {"type": "workflow", "payload": {**parameters, "inputArtifactRef": "art_input"}})
    response = test_client.post("/api/executions", json=submitted)
    assert retained == before
    if context in {"matched", "clear"}:
        assert response.status_code == 201, response.text
        admitted = service.create_execution.await_args.kwargs["initial_parameters"]
        assert admitted.get("assessmentProject") == selected
    else:
        assert response.status_code == 422, response.text
        assert response.json()["detail"]["code"] == "invalid_assessment_project"
        assert "Rebuild the input artifact from the reviewed draft" in response.text
        service.create_execution.assert_not_awaited()
    artifact_service.read.assert_awaited_once()


def test_assessment_project_preset_cannot_introduce_unbound_metadata(client, monkeypatch):
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()

    async def expand_preset(*, task_payload, **_kwargs):
        task_payload["tool"] = {"name": "security.assess", "inputs": {
            "assessmentProject": _assessment_project_snapshot(),
        }}

    monkeypatch.setattr(executions_module, "_expand_goal_preset_for_workflow_submission", expand_preset)
    response = test_client.post("/api/executions", json={"type": "workflow", "payload": {
        "workflow": {"instructions": "Compare", "runtime": {"mode": "codex"}},
    }})
    assert response.status_code == 422, response.text
    assert "payload.assessmentProject" in response.json()["detail"]["message"]
    service.create_execution.assert_not_awaited()


@pytest.mark.parametrize("retained", [False, True])
@pytest.mark.parametrize("update_name", ["RequestRerun"])
def test_assessment_project_edit_rejects_new_input_artifact_context_mismatch(
    client,
    monkeypatch,
    update_name,
    retained,
):
    test_client, service, _user = client
    monkeypatch.setattr(settings.temporal_dashboard, "actions_enabled", True)
    record = _build_execution_record(has_workflow_input_snapshot=False)
    record.parameters = {
        "assessmentProject": _assessment_project_snapshot(),
        "workflow": {"instructions": "Original"},
    }
    service.describe_execution.return_value = record
    service.update_execution.return_value = {
        "workflow_id": record.workflow_id,
        "accepted": True,
        "applied": "immediate",
        "message": "ok",
    }
    patch = {"workflow": {"instructions": "Edited"}}
    if retained:
        record.input_ref = "art_edited"
        patch["assessmentProject"] = _assessment_project_snapshot(assets=["changed"])
    mismatch = _build_original_workflow_input_snapshot_payload(
        source_kind="edit",
        payload={
            "assessmentProject": record.parameters["assessmentProject"]
            if retained
            else _assessment_project_snapshot(assets=["other"])
        },
        task_payload={"instructions": "Edited"},
    )
    artifact_service = SimpleNamespace(
        read=AsyncMock(return_value=(None, json.dumps(mismatch).encode()))
    )
    monkeypatch.setattr(
        executions_module,
        "get_temporal_artifact_service",
        _caller_owned_artifact_factory(artifact_service),
    )
    monkeypatch.setattr(
        executions_module,
        "_persist_original_workflow_input_snapshot_from_parameters",
        AsyncMock(return_value=""),
    )
    response = test_client.post(
        f"/api/executions/{record.workflow_id}/update",
        json={
            "updateName": update_name,
            "inputArtifactRef": "art_edited",
            "parametersPatch": patch,
        },
    )
    assert response.status_code == 422, response.text
    assert "Rebuild the input artifact from the reviewed draft" in response.text
    service.update_execution.assert_not_awaited()


def _assessment_selector_workflow(shape, selector, snapshot, *, metadata_key="assessmentProject"):
    inputs = {
        "scope": {"assets": ["checkout"], "exclusions": []},
        "tools": [], "reviewRef": "art_review",
        "budget": {"baseSeconds": 60, "maxSeconds": 120, "progressStallSeconds": 30},
        "credentialRefs": [], "networkRefs": [], metadata_key: snapshot,
    }
    selected = {**selector, "inputs": inputs}
    workflow = {"instructions": "Compare checkout", "runtime": {"mode": "codex"}}
    if shape == "root":
        workflow["tool"] = selected
        workflow["steps"] = [{"instructions": "Keep the unrelated step"}]
    elif shape == "root_skill":
        workflow["tool"] = {}
        workflow["skill"] = selected
    else:
        step = {"instructions": "Compare checkout"}
        if shape == "tool_step":
            step.update(type=" TOOL ", tool=selected)
        elif shape == "skill_step":
            step.update(type="skill", skill=selected)
        else:
            step["tool"] = selected
        workflow["steps"] = [step]
    return workflow


@pytest.mark.parametrize("shape", ["root", "root_skill", "tool_step", "skill_step", "fallback_step"])
@pytest.mark.parametrize("variant", ["conflicting_alias", "snake_metadata"])
@pytest.mark.parametrize("serialized", [False, True])
def test_assessment_project_selector_cannot_hide_unadmitted_metadata(
    client, shape, variant, serialized,
):
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()
    selector = {"id": "security.assess", "name": "other"} if variant == "conflicting_alias" else {"id": " security.assess "}
    workflow = _assessment_selector_workflow(shape, selector,
        _assessment_project_snapshot(credentialRefs=["db://missing"]),
        metadata_key="assessment_project" if variant == "snake_metadata" else "assessmentProject")
    parameters = {"workflow": workflow}
    submitted = ({"workflowType": "MoonMind.UserWorkflow", "initialParameters": parameters}
        if serialized else {"type": "workflow", "payload": parameters})
    response = test_client.post("/api/executions", json=submitted)
    assert response.status_code == 422, response.text
    assert response.json()["detail"]["code"] == "invalid_assessment_project"
    service.create_execution.assert_not_awaited()


@pytest.mark.parametrize("shape", ["root", "root_skill", "tool_step", "skill_step", "fallback_step"])
@pytest.mark.parametrize("clear", [False, True])
@pytest.mark.parametrize("metadata_key", ["assessmentProject", "assessment_project"])
def test_assessment_project_selector_defaults_and_clear_are_canonical(
    client, shape, clear, metadata_key,
):
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()
    snapshot = _assessment_project_snapshot()
    workflow = _assessment_selector_workflow(shape, {"id": " security.assess "},
        _assessment_project_snapshot(credentialRefs=["db://missing"]), metadata_key=metadata_key)
    response = test_client.post("/api/executions", json={"type": "workflow", "payload": {
        "assessmentProject": None if clear else snapshot, "workflow": workflow,
    }})
    assert response.status_code == 201, response.text
    admitted = service.create_execution.await_args.kwargs["initial_parameters"]["workflow"]
    node = admitted if shape.startswith("root") else admitted["steps"][0]
    selector = node.get("tool") or node["skill"]
    for inputs in (selector["inputs"], node.get("inputs", {})):
        assert "assessment_project" not in inputs
        if clear:
            assert "assessmentProject" not in inputs
        elif inputs:
            assert inputs["assessmentProject"] == snapshot


@pytest.mark.parametrize("shape", ["root", "tool_step", "skill_step", "fallback_step"])
@pytest.mark.parametrize("metadata_key", ["assessmentProject", "assessment_project"])
@pytest.mark.parametrize("context", ["unbound", "matched", "clear"])
def test_assessment_project_artifact_selector_metadata_aliases(
    client, monkeypatch, shape, metadata_key, context,
):
    test_client, service, _user = client
    service.create_execution.return_value = _build_execution_record()
    snapshot = _assessment_project_snapshot()
    selected = None if context == "clear" else snapshot
    artifact_source = {} if context == "unbound" else {"assessmentProject": selected}
    retained = _build_original_workflow_input_snapshot_payload(
        source_kind="create", payload=artifact_source,
        task_payload=_assessment_selector_workflow(shape,
            {"id": "security.assess", "name": " security.assess "}, selected,
            metadata_key=metadata_key),
    )
    body = json.dumps(retained).encode()
    artifact_service = SimpleNamespace(read=AsyncMock(return_value=(None, body)))
    monkeypatch.setattr(executions_module, "get_temporal_artifact_service", _caller_owned_artifact_factory(artifact_service))
    monkeypatch.setattr(executions_module, "_persist_original_workflow_input_snapshot_from_parameters", AsyncMock(return_value=""))
    parameters = {"workflow": {"instructions": "Compare", "runtime": {"mode": "codex"}}}
    if context != "unbound":
        parameters["assessmentProject"] = selected
    response = test_client.post("/api/executions", json={
        "workflowType": "MoonMind.UserWorkflow", "initialParameters": parameters,
        "inputArtifactRef": "art_input",
    })
    if context == "unbound":
        assert response.status_code == 422, response.text
        assert response.json()["detail"]["code"] == "invalid_assessment_project"
        service.create_execution.assert_not_awaited()
    else:
        assert response.status_code == 201, response.text
    assert json.dumps(retained).encode() == body
    artifact_service.read.assert_awaited_once()


@pytest.mark.parametrize("serialized", [False, True])
@pytest.mark.parametrize("clear", [False, True])
def test_assessment_project_recurring_create_freezes_effective_tool_inputs(
    client, serialized, clear
):
    from moonmind.security.assessments import AssessmentRequest

    test_client, execution_service, _user = client
    snapshot = _assessment_project_snapshot()
    inputs = {"reviewRef": "art_review"}
    if clear:
        inputs.update(
            scope={"assets": ["explicit"], "exclusions": []},
            tools=[],
            budget={"baseSeconds": 60, "maxSeconds": 120, "progressStallSeconds": 30},
            credentialRefs=[],
            networkRefs=[],
            assessment_project=snapshot,
        )
    parameters = {
        "assessmentProject": None if clear else snapshot,
        "workflow": {
            "instructions": "Compare retained evidence",
            "runtime": {"mode": "codex"},
            "steps": [
                {"type": "tool", "tool": {"id": "security.assess", "inputs": inputs}}
            ],
        },
    }
    schedule = {"mode": "recurring", "cron": "0 * * * *"}
    submitted = (
        {
            "workflowType": "MoonMind.UserWorkflow",
            "initialParameters": parameters,
            "schedule": schedule,
        }
        if serialized
        else {"type": "workflow", "payload": {**parameters, "schedule": schedule}}
    )
    with patch(
        "api_service.services.recurring_workflows_service.RecurringWorkflowsService"
    ) as service_cls:
        recurring = service_cls.return_value
        recurring.create_definition = AsyncMock(
            return_value=SimpleNamespace(
                id=uuid4(),
                name="Assessment",
                cron="0 * * * *",
                timezone="UTC",
                next_run_at=datetime.now(UTC),
            )
        )
        response = test_client.post("/api/executions", json=submitted)
    assert response.status_code == 201, response.text
    stored = recurring.create_definition.await_args.kwargs["target"][
        "initialParameters"
    ]
    assert stored["assessmentProject"] == (None if clear else snapshot)
    stored_inputs = stored["workflow"]["steps"][0]["tool"]["inputs"]
    if clear:
        assert "assessmentProject" not in stored_inputs
        assert "assessment_project" not in stored_inputs
    else:
        assert stored_inputs["assessmentProject"] == snapshot
        assert stored_inputs["scope"]["assets"] == ["checkout"]
        assert stored_inputs["credentialRefs"] == stored_inputs["networkRefs"] == []
    parsed = AssessmentRequest.model_validate(stored_inputs)
    assert (
        parsed.assessment_project.model_dump(mode="json", by_alias=True)
        if parsed.assessment_project is not None
        else None
    ) == (None if clear else snapshot)
    execution_service.create_execution.assert_not_awaited()


@pytest.mark.parametrize("operation", ["serialized", "RequestRerun"])
@pytest.mark.parametrize("clear", [False, True])
def test_assessment_project_canonicalizes_both_retained_workflow_containers(
    client, monkeypatch, operation, clear
):
    test_client, service, _user = client
    monkeypatch.setattr(settings.temporal_dashboard, "actions_enabled", True)
    stale = _assessment_project_snapshot(assets=["old"])
    selected = None if clear else _assessment_project_snapshot(assets=["new"])
    task = _assessment_selector_workflow(
        "tool_step", {"id": "security.assess"}, stale, metadata_key="assessment_project"
    )
    parameters = {"assessmentProject": stale, "workflow": {}, "task": task}
    record = _build_execution_record(has_workflow_input_snapshot=False)
    record.parameters = parameters
    service.describe_execution.return_value = record
    service.create_execution.return_value = record
    service.update_execution.return_value = {
        "workflow_id": record.workflow_id,
        "accepted": True,
        "applied": "immediate",
        "message": "ok",
    }
    monkeypatch.setattr(
        executions_module,
        "_persist_original_workflow_input_snapshot_from_parameters",
        AsyncMock(return_value=""),
    )
    if operation == "serialized":
        response = test_client.post(
            "/api/executions",
            json={
                "workflowType": "MoonMind.UserWorkflow",
                "initialParameters": {**parameters, "assessmentProject": selected},
            },
        )
        assert response.status_code == 201, response.text
        admitted = service.create_execution.await_args.kwargs["initial_parameters"]
    else:
        response = test_client.post(
            f"/api/executions/{record.workflow_id}/update",
            json={
                "updateName": operation,
                "parametersPatch": {"assessmentProject": selected},
            },
        )
        assert response.status_code == 200, response.text
        admitted = service.update_execution.await_args.kwargs["parameters_patch"]
    inputs = admitted["task"]["steps"][0]["tool"]["inputs"]
    assert "assessment_project" not in inputs
    if clear:
        assert "assessmentProject" not in inputs
    else:
        assert inputs["assessmentProject"] == selected


@pytest.mark.parametrize("serialized", [False, True])
def test_assessment_preview_and_create_bind_exact_reviewed_plan(
    client, monkeypatch, serialized
):
    from api_service.services import assessment_authorizations
    from moonmind.security.assessment_authorizations import AssessmentAuthorizations
    from tests.unit.security.test_assessment_authorizations import (
        current_saved_authorization as saved,
    )

    test_client, service, _ = client
    admission = OperatorAdmission(via="loopback")
    for dependency in tuple(test_client.app.dependency_overrides):
        if getattr(dependency, "__name__", "") in {
            "get_instance_access",
            "get_instance_access_optional",
            "_current_user_fallback",
            "_strict_current_user",
            "_optional_current_user",
        }:
            test_client.app.dependency_overrides[dependency] = lambda: admission
    record = AssessmentAuthorizations.model_validate(saved()).authorizations[0]
    monkeypatch.setattr(
        assessment_authorizations,
        "load_assessment_authorization",
        AsyncMock(return_value=record),
    )
    body = _assessment_workflow_request(None)
    body["payload"].pop("assessmentScope")
    body["payload"]["assessmentAuthorizationRef"] = record.ref
    parameters = body["payload"]
    reviewed_payload = (
        {
            "workflowType": "MoonMind.UserWorkflow",
            "initialParameters": parameters,
            "title": "Reviewed assessment",
            "failurePolicy": "continue",
        }
        if serialized
        else parameters
    )
    preview = test_client.post(
        "/api/executions/assessment-proposal",
        json={"payload": reviewed_payload, "authorizationRef": record.ref},
    )
    assert preview.status_code == 200, preview.text
    service.create_execution.assert_not_awaited()
    parameters["assessmentReview"] = preview.json()
    submitted = reviewed_payload if serialized else body
    edited = copy.deepcopy(submitted)
    edited_parameters = edited["initialParameters"] if serialized else edited["payload"]
    edited_parameters["workflow"]["instructions"] += " Also assess another target."
    rejected = test_client.post("/api/executions", json=edited)
    assert rejected.status_code == 409, rejected.text
    service.create_execution.assert_not_awaited()
    service.create_execution.return_value = _build_execution_record()
    response = test_client.post("/api/executions", json=submitted)
    assert response.status_code == 201, response.text
    parameters = service.create_execution.await_args.kwargs["initial_parameters"]
    assert parameters["assessmentScope"] == preview.json()["scope"]
    assert (
        parameters["assessmentReview"]["proposalDigest"]
        == preview.json()["proposalDigest"]
    )
    assert parameters["assessmentReview"]["admission"]["via"] == "loopback"


@pytest.mark.parametrize("operation", ["workflow", "task", "RequestRerun"])
@pytest.mark.parametrize("initial_key", ["initialParameters", "initial_parameters"])
def test_assessment_nested_envelope_cannot_hide_changed_executed_plan(
    client, monkeypatch, operation, initial_key
):
    from api_service.services import assessment_authorizations
    from api_service.services.assessment_engagements import assessment_edit_material
    from moonmind.security.assessment_authorizations import (
        AssessmentAuthorizations,
        authorization_scope,
    )
    from tests.unit.security.test_assessment_authorizations import (
        current_saved_authorization,
    )

    test_client, service, _ = client
    operator = OperatorAdmission(via="loopback")
    for dependency in tuple(test_client.app.dependency_overrides):
        if getattr(dependency, "__name__", "") in {
            "get_instance_access",
            "get_instance_access_optional",
            "_current_user_fallback",
            "_strict_current_user",
            "_optional_current_user",
        }:
            test_client.app.dependency_overrides[dependency] = lambda: operator
    monkeypatch.setattr(settings.temporal_dashboard, "actions_enabled", True)
    authorization = AssessmentAuthorizations.model_validate(
        current_saved_authorization()
    ).authorizations[0]
    monkeypatch.setattr(
        assessment_authorizations,
        "load_assessment_authorization",
        AsyncMock(return_value=authorization),
    )
    source = _build_execution_record(has_workflow_input_snapshot=False)
    source.parameters = {
        "assessmentScope": authorization_scope(authorization).model_dump(
            mode="json", by_alias=True, exclude_none=True
        ),
        "workflow": {"instructions": "Original", "runtime": {"mode": "codex"}},
    }
    service.describe_execution.return_value = source
    service.create_execution.return_value = _build_execution_record()
    service.update_execution.return_value = {
        "workflow_id": source.workflow_id,
        "accepted": True,
        "applied": "immediate",
        "message": "Accepted",
    }
    monkeypatch.setattr(
        executions_module,
        "_persist_original_workflow_input_snapshot_from_parameters",
        AsyncMock(return_value=""),
    )
    parameters = _assessment_workflow_request(None)["payload"]
    parameters.pop("assessmentScope")
    parameters["assessmentAuthorizationRef"] = authorization.ref
    workflow_key = "task" if operation == "task" else "workflow"
    if workflow_key == "task":
        parameters["task"] = parameters.pop("workflow")
    editing = operation == "RequestRerun"
    preview_request = {
        "authorizationRef": authorization.ref,
        "payload": parameters,
        **({"executionId": source.workflow_id} if editing else {}),
    }
    preview = test_client.post(
        "/api/executions/assessment-proposal", json=preview_request
    )
    assert preview.status_code == 200, preview.text
    reviewed_material = (
        assessment_edit_material(source, parameters) if editing else copy.deepcopy(parameters)
    )
    parameters["assessmentReview"] = preview.json()
    parameters["workflowType"] = "MoonMind.UserWorkflow"
    parameters[initial_key] = reviewed_material
    parameters[workflow_key]["instructions"] = "Different work that was never reviewed"
    if editing:
        response = test_client.post(
            f"/api/executions/{source.workflow_id}/update",
            json={"updateName": operation, "parametersPatch": parameters},
        )
    else:
        response = test_client.post(
            "/api/executions", json={"type": operation, "payload": parameters}
        )
    assert response.status_code == 422, response.text
    service.create_execution.assert_not_awaited()
    service.update_execution.assert_not_awaited()
    rejected_preview = test_client.post(
        "/api/executions/assessment-proposal", json=preview_request
    )
    assert rejected_preview.status_code == 422, rejected_preview.text


@pytest.mark.parametrize("update_name", ["RequestRerun"])
@pytest.mark.parametrize("legacy", [False, True])
def test_assessment_edit_cannot_clear_retained_authority_to_skip_review(
    client, monkeypatch, update_name, legacy
):
    from moonmind.security.assessment_authorizations import authorization_scope
    from tests.unit.services.test_assessment_engagements import record as authorization_record

    test_client, service, _ = client
    operator = OperatorAdmission(via="loopback")
    for dependency in tuple(test_client.app.dependency_overrides):
        if getattr(dependency, "__name__", "") in {
            "get_instance_access",
            "get_instance_access_optional",
            "_current_user_fallback",
            "_strict_current_user",
            "_optional_current_user",
        }:
            test_client.app.dependency_overrides[dependency] = lambda: operator
    monkeypatch.setattr(settings.temporal_dashboard, "actions_enabled", True)
    authorization = authorization_record()
    source = _build_execution_record(has_workflow_input_snapshot=False)
    source.parameters = {
        "assessmentScope": (
            authorization.scope if legacy else authorization_scope(authorization)
        ).model_dump(mode="json", by_alias=True, exclude_none=True),
        "workflow": {"instructions": "Scoped work", "runtime": {"mode": "codex"}},
    }
    if not legacy:
        source.parameters["assessmentAuthorizationRef"] = authorization.ref
        source.parameters["assessmentReview"] = {"retained": "readable review"}
    service.describe_execution.return_value = source
    service.update_execution.return_value = {
        "workflow_id": source.workflow_id,
        "accepted": True,
        "applied": "immediate",
        "message": "Accepted",
    }
    monkeypatch.setattr(
        executions_module,
        "_persist_original_workflow_input_snapshot_from_parameters",
        AsyncMock(return_value=""),
    )
    response = test_client.post(
        f"/api/executions/{source.workflow_id}/update",
        json={
            "updateName": update_name,
            "parametersPatch": {
                "assessmentScope": None,
                "assessmentAuthorizationRef": None,
                "assessmentReview": None,
                "workflow": {
                    "instructions": "Unrestricted changed work",
                    "runtime": {"mode": "codex"},
                },
            },
        },
    )
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "assessment_review_required"
    service.update_execution.assert_not_awaited()


@pytest.mark.parametrize("later_change", ["run_advanced", "revoked"])
@pytest.mark.parametrize("retry_change", ["same", "parameters", "action", "key"])
def test_assessment_edit_reconciles_only_exact_accepted_receipt(
    client, monkeypatch, later_change, retry_change
):
    from api_service.services import assessment_authorizations
    from api_service.services.assessment_authorizations import AssessmentAuthorizationDenied
    from api_service.services.assessment_engagements import assessment_edit_material, build_assessment_proposal
    from moonmind.security.assessment_authorizations import authorization_scope
    from tests.unit.services.test_assessment_engagements import record as authorization_record

    test_client, service, _ = client
    operator = OperatorAdmission(via="loopback")
    for dependency in tuple(test_client.app.dependency_overrides):
        if getattr(dependency, "__name__", "") in {
            "get_instance_access", "get_instance_access_optional", "_current_user_fallback",
            "_strict_current_user", "_optional_current_user",
        }:
            test_client.app.dependency_overrides[dependency] = lambda: operator
    monkeypatch.setattr(settings.temporal_dashboard, "actions_enabled", True)
    authorization = authorization_record()
    source = _build_execution_record(has_workflow_input_snapshot=False)
    source.parameters = {
        "assessmentScope": authorization_scope(authorization).model_dump(mode="json", by_alias=True),
        "assessmentAuthorizationRef": authorization.ref,
        "workflow": {"instructions": "Original", "runtime": {"mode": "codex"}},
    }
    patch = {
        "assessmentAuthorizationRef": authorization.ref,
        "workflow": {"instructions": "Reviewed change", "runtime": {"mode": "codex"}},
    }
    patch["assessmentReview"] = build_assessment_proposal(
        assessment_edit_material(source, patch), authorization
    )
    request = {
        "updateName": "RequestRerun", "parametersPatch": patch,
        "idempotencyKey": "accepted-reviewed-edit",
    }
    accepted = {
        "accepted": True, "applied": "continue_as_new", "message": "Already accepted",
        "workflow_id": source.workflow_id,
    }
    source.last_update_idempotency_key = request["idempotencyKey"]
    source.last_update_response = {
        **accepted,
        "requestDigest": executions_module.compute_request_digest(
            executions_module.UpdateExecutionRequest.model_validate(request).model_dump(
                mode="json", by_alias=True, exclude={"idempotency_key"}
            )
        ),
    }
    source.parameters = {**source.parameters, **patch}
    if later_change == "run_advanced":
        source.run_id = "accepted-successor-run"
    loader = AsyncMock(return_value=authorization)
    if later_change == "revoked":
        loader.side_effect = AssessmentAuthorizationDenied("assessment was revoked")
    monkeypatch.setattr(assessment_authorizations, "load_assessment_authorization", loader)
    service.describe_execution.return_value = source
    service.update_execution.return_value = accepted
    snapshot = AsyncMock(return_value="")
    monkeypatch.setattr(executions_module, "_persist_original_workflow_input_snapshot_from_parameters", snapshot)
    if retry_change == "parameters":
        request["parametersPatch"]["workflow"]["instructions"] = "Different work"
    elif retry_change == "action":
        request["updateName"] = "SetTitle"
        request["title"] = "Different action"
    elif retry_change == "key":
        request["idempotencyKey"] = "new-unaccepted-edit"
    response = test_client.post(f"/api/executions/{source.workflow_id}/update", json=request)
    if retry_change == "same":
        assert response.status_code == 200, response.text
        assert response.json()["message"] == "Already accepted"
        loader.assert_not_awaited()
    else:
        assert response.status_code in {403, 409}, response.text
    service.update_execution.assert_not_awaited()
    snapshot.assert_not_awaited()


@pytest.mark.parametrize("update_name", ["RequestRerun"])
@pytest.mark.parametrize("reviewed", [False, True])
def test_assessment_edit_cannot_replace_plan_artifact_after_review(
    client, monkeypatch, update_name, reviewed
):
    from api_service.services import assessment_authorizations
    from api_service.services.assessment_engagements import (
        build_assessment_proposal,
        assessment_edit_material,
    )
    from moonmind.security.assessment_authorizations import (
        AssessmentAuthorizations,
        authorization_scope,
    )
    from tests.unit.security.test_assessment_authorizations import (
        current_saved_authorization as saved,
    )

    test_client, service, _ = client
    operator = OperatorAdmission(via="loopback")
    for dependency in tuple(test_client.app.dependency_overrides):
        if getattr(dependency, "__name__", "") in {
            "get_instance_access",
            "get_instance_access_optional",
            "_current_user_fallback",
            "_strict_current_user",
            "_optional_current_user",
        }:
            test_client.app.dependency_overrides[dependency] = lambda: operator
    monkeypatch.setattr(settings.temporal_dashboard, "actions_enabled", True)
    authorization = AssessmentAuthorizations.model_validate(saved()).authorizations[0]
    monkeypatch.setattr(
        assessment_authorizations,
        "load_assessment_authorization",
        AsyncMock(return_value=authorization),
    )
    record = _build_execution_record(has_workflow_input_snapshot=False)
    record.parameters = {
        "assessmentScope": authorization_scope(authorization).model_dump(
            mode="json", by_alias=True, exclude_none=True
        ),
        "workflow": {"instructions": "Original", "runtime": {"mode": "codex"}},
    }
    service.describe_execution.return_value = record
    service.update_execution.return_value = {
        "workflow_id": record.workflow_id,
        "accepted": True,
        "applied": "immediate",
        "message": "ok",
    }
    monkeypatch.setattr(
        executions_module,
        "_persist_original_workflow_input_snapshot_from_parameters",
        AsyncMock(return_value=""),
    )
    patch = {
        "workflow": {
            "instructions": "Reviewed revised work",
            "runtime": {"mode": "codex"},
        },
        "assessmentAuthorizationRef": authorization.ref,
    }
    if reviewed:
        patch.update({"workspace": None, "planArtifactRef": "art_unreviewed"})
    patch["assessmentReview"] = build_assessment_proposal(
        (
            assessment_edit_material(
                record, patch, plan_artifact_ref=patch.get("planArtifactRef")
            )
            if reviewed
            else patch
        ),
        authorization,
    )
    response = test_client.post(
        f"/api/executions/{record.workflow_id}/update",
        json={
            "updateName": update_name,
            "parametersPatch": patch,
            "planArtifactRef": "art_unreviewed",
        },
    )
    if reviewed:
        assert response.status_code == 200, response.text
        applied = service.update_execution.await_args.kwargs
        assert applied["request_digest"] == executions_module.compute_request_digest(
            UpdateExecutionRequest(
                updateName=update_name,
                parametersPatch=patch,
                planArtifactRef="art_unreviewed",
            ).model_dump(mode="json", by_alias=True, exclude={"idempotency_key"})
        )
        assert applied["parameters_patch"]["workspaceSpec"] is None
        assert applied["plan_artifact_ref"] == "art_unreviewed"
        assert (
            applied["parameters_patch"]["assessmentReview"]["proposalDigest"]
            == patch["assessmentReview"]["proposalDigest"]
        )
    else:
        assert response.status_code == 409, response.text
        assert response.json()["detail"]["code"] == "assessment_review_required"
        service.update_execution.assert_not_awaited()
def test_create_model_processing_denial_is_actionable_before_start(client):
    from moonmind.workflows.temporal.artifacts import TemporalArtifactAuthorizationError

    test_client, service, _user = client
    provider = SimpleNamespace(profile_id="review-selected", provider_id="openai")
    session = SimpleNamespace(
        get=AsyncMock(side_effect=[provider, None]), commit=AsyncMock()
    )
    test_client.app.dependency_overrides[get_async_session] = lambda: session
    snapshot = {
        "schemaVersion": "moonmind.omnigent-agent-profile-snapshot.v1",
        "profileId": "review-profile",
        "version": 1,
        "digest": "sha256:" + "a" * 64,
        "providerProfileRef": "review-selected",
        "executionProfileRef": "omnigent-codex@1",
        "launchPolicyRef": "codex-on-demand@1",
        "agentId": "upstream-codex-agent",
        "document": {
            "model": {"settings": {}},
            "capture": {},
            "workspace": {"mutation": "allowed"},
        },
    }
    message = (
        "Local-only model delivery is unavailable; retained evidence remains available."
    )
    compiler = AsyncMock(side_effect=TemporalArtifactAuthorizationError(message))
    with (
        patch(
            "api_service.api.routers.executions.resolve_agent_profile_snapshot",
            new=AsyncMock(return_value=snapshot),
        ),
        patch(
            "api_service.services.omnigent_execution_plan_service.persist_json_artifact",
            new=AsyncMock(return_value=("art_task", "sha256:" + "b" * 64)),
        ),
        patch(
            "api_service.services.omnigent_execution_plan_service.compile_and_persist_execution_plan",
            new=compiler,
        ),
        patch(
            "api_service.api.routers.executions.get_temporal_artifact_service",
            return_value=SimpleNamespace(),
        ),
    ):
        response = test_client.post(
            "/api/executions",
            json={
                "type": "workflow",
                "payload": {
                    "targetRuntime": "omnigent",
                    "agentProfile": {
                        "profileId": "review-profile",
                        "providerProfileRef": "review-selected",
                    },
                    "workflow": {
                        "instructions": "Review selected evidence.",
                        "runtime": {"mode": "omnigent"},
                    },
                },
            },
        )
    assert response.status_code == 422, response.text
    assert response.json()["detail"]["message"] == message
    compiler.assert_awaited_once()
    service.create_execution.assert_not_awaited()


@pytest.mark.parametrize("selected_profile", ["profile-a", "profile-b"])
@pytest.mark.parametrize("child_context", ["omitted", "same", "clear", "replace"])
def test_fanout_preserves_parent_processing_even_with_explicit_recipient(
    client,
    monkeypatch,
    selected_profile,
    child_context,
):
    from api_service.services.assessment_model_delivery import (
        require_execution_model_delivery,
    )
    from tests.unit.services.test_assessment_model_delivery import source

    test_client, service, user = client
    for dependency in tuple(test_client.app.dependency_overrides):
        if getattr(dependency, "__name__", "") in {
            "_current_user_fallback",
            "_strict_current_user",
            "_optional_current_user",
            "get_instance_access",
            "get_instance_access_optional",
        }:
            test_client.app.dependency_overrides[dependency] = lambda: None
    parent = source({"allowedProfileRefs": ["profile-a"]})
    parent.workflow_id = "mm:parent-task"
    parent.owner_id = user.id
    parent.owner_type = "user"
    parent.memo = {}
    parent.search_attributes = {}
    parent.parameters.update(targetRuntime="codex_cli", profileId="profile-a")
    service.describe_execution.return_value = parent
    service.create_execution.return_value = _build_execution_record(
        owner_id=str(user.id)
    )
    provider = SimpleNamespace(profile_id=selected_profile, provider_id="openai")

    async def get_row(kind, key):
        if kind is TemporalExecutionCanonicalRecord and key == parent.workflow_id:
            return parent
        if kind is ManagedAgentProviderProfile:
            return provider
        return None

    session = SimpleNamespace(
        get=AsyncMock(side_effect=get_row), commit=AsyncMock(), refresh=AsyncMock()
    )
    test_client.app.dependency_overrides[get_async_session] = lambda: session
    snapshot = {
        "schemaVersion": "moonmind.omnigent-agent-profile-snapshot.v1",
        "profileId": "review-profile",
        "version": 1,
        "digest": "sha256:" + "a" * 64,
        "providerProfileRef": selected_profile,
        "executionProfileRef": "omnigent-codex@1",
        "launchPolicyRef": "codex-on-demand@1",
        "agentId": "upstream-codex-agent",
        "document": {
            "model": {"settings": {}},
            "capture": {},
            "workspace": {"mutation": "allowed"},
        },
    }
    binding = OmnigentExecutionPlanBinding(
        planRef="omnigent-execution-plan:sha256:" + "b" * 64,
        planDigest="sha256:" + "b" * 64,
        planArtifactRef="art_plan",
        taskInputSnapshotRef="art_task",
        taskInputSnapshotDigest="sha256:" + "c" * 64,
    )

    async def compile_plan(**kwargs):
        require_execution_model_delivery(
            kwargs["initial_parameters"], profile_ref=selected_profile
        )
        return _compiled_plan_result(
            binding=binding,
            artifact_refs=("art_plan",),
            resolved_skillset_ref="art_skills",
        )

    monkeypatch.setattr(
        executions_module,
        "resolve_agent_profile_snapshot",
        AsyncMock(return_value=snapshot),
    )
    monkeypatch.setattr(
        executions_module,
        "get_temporal_artifact_service",
        lambda *args, **kwargs: SimpleNamespace(),
    )
    monkeypatch.setattr(
        "api_service.services.omnigent_execution_plan_service.persist_json_artifact",
        AsyncMock(return_value=("art_task", "sha256:" + "c" * 64)),
    )
    monkeypatch.setattr(
        "api_service.services.omnigent_execution_plan_service.compile_and_persist_execution_plan",
        compile_plan,
    )
    response = test_client.post(
        "/api/executions",
        headers={
            "Authorization": f"Bearer {_execution_fanout_token()}",
            "X-MoonMind-Execution-Fanout": "v1",
        },
        json={
            "type": "workflow",
            "payload": {
                "runtimeInheritance": "caller",
                **(
                    {
                        "assessmentProject": (
                            None
                            if child_context == "clear"
                            else source({"modelDelivery": "allowed"}).parameters[
                                "assessmentProject"
                            ]
                            if child_context == "replace"
                            else parent.parameters["assessmentProject"]
                        )
                    }
                    if child_context != "omitted"
                    else {}
                ),
                "targetRuntime": "omnigent",
                "agentProfile": {
                    "profileId": "review-profile",
                    "providerProfileRef": selected_profile,
                },
                "workflow": {
                    "idempotencyKey": "assessment-child:" + selected_profile,
                    "instructions": "Review selected evidence.",
                    "runtime": {
                        "mode": "omnigent",
                        "providerProfileRef": selected_profile,
                    },
                },
            },
        },
    )
    if child_context in {"clear", "replace"}:
        assert response.status_code == 422, response.text
        assert "cannot remove or replace" in response.json()["detail"]["message"]
        service.create_execution.assert_not_awaited()
    elif selected_profile == "profile-b":
        assert response.status_code == 422, response.text
        assert "outside" in response.json()["detail"]["message"]
        service.create_execution.assert_not_awaited()
    else:
        assert response.status_code == 201, response.text
        parameters = service.create_execution.await_args.kwargs["initial_parameters"]
        assert parameters["assessmentProject"] == parent.parameters["assessmentProject"]


def test_list_executions_one_time_origin_filter_and_cancel_capability(monkeypatch):
    from api_service.api.routers import executions

    row = _visibility_row(
        "mm:one-time", status=WorkflowExecutionStatus.RUNNING, mm_state="scheduled",
        start_time=datetime(2026, 4, 4, 18, 0, tzinfo=UTC),
        memo={"waiting_reason": "operator_paused", "paused": True, "attention_required": True},
    )
    row.search_attributes["mm_scheduled_for"] = "2026-04-05T18:00:00Z"
    recurring = _visibility_row(
        "mm:recurring-run-now", status=WorkflowExecutionStatus.RUNNING,
        mm_state="scheduled", start_time=datetime(2026, 4, 4, 18, 0, tzinfo=UTC),
    )
    recurring.search_attributes["TemporalScheduledById"] = "daily-sweep"
    client = _dashboard_list_temporal_client([row, recurring], next_page_token=b"next")
    app, _, _ = _dashboard_list_app(client)
    allowed = AsyncMock(return_value=True)
    monkeypatch.setattr(executions, "may_access_run", allowed)
    with TestClient(app) as http:
        default = http.get("/api/executions", params={"stateIn":"scheduled"})
        assert default.status_code == 200
        assert "TemporalScheduledById" not in client.list_workflows.call_args.kwargs["query"]
        assert "canCancel" not in default.json()["items"][0]
        result = http.get("/api/executions", params={
            "stateIn":"scheduled", "excludeScheduleRuns":"true",
        })
        assert result.status_code == 200, result.text
        query = client.list_workflows.call_args.kwargs["query"]
        assert "TemporalScheduledById IS NULL" in query
        assert 'mm_state="scheduled"' in query and 'ExecutionStatus="Running"' in query
        assert "ORDER BY" not in query
        body = result.json()
        assert body["nextPageToken"]
        assert [item["workflowId"] for item in body["items"]] == ["mm:one-time"]
        item = body["items"][0]
        assert item["waitingReason"] == "operator_paused"
        assert item["canCancel"] is True
        allowed.return_value = False
        denied = http.get("/api/executions", params={
            "stateIn":"scheduled", "excludeScheduleRuns":"true",
        })
        assert denied.json()["items"][0]["canCancel"] is False
