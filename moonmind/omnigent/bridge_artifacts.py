"""Artifact publication boundary for Omnigent bridge execution.

Owned by MM-1158: this module publishes bridge evidence as MoonMind artifact
refs and assembles the terminal ``AgentRunResult`` returned to workflows.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import logging
import mimetypes
import os.path
import re
import tempfile
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlsplit, urlunsplit

from moonmind.omnigent.capture_settings import (
    DEFAULT_RETENTION_DAYS,
    CaptureSettings,
    resolve_capture_settings,
)
from moonmind.omnigent.child_sessions import (
    CHILD_LISTING_TIMEOUT_SECONDS,
    ObservedChildSessions,
    delegated_child_sessions,
    listed_child_sessions,
)
from moonmind.omnigent.control_plane import metrics as control_plane_metrics
from moonmind.omnigent.control_plane import spans as control_plane_spans
from moonmind.omnigent.failure_classification import (
    OmnigentFailureReason,
    classify_omnigent_failure,
    failure_class_for_terminal_status,
)
from moonmind.omnigent.settings import resolved_server_url
from moonmind.schemas.agent_runtime_models import AgentExecutionRequest, AgentRunResult
from moonmind.utils.logging import redact_sensitive_payload, redact_sensitive_text
from moonmind.workflows.adapters.omnigent_client import (
    OmnigentHttpClient,
    OmnigentPatchUnsupportedError,
    OmnigentResourceTooLargeError,
)
from moonmind.workflows.provider_failures import (
    ProviderFailureEvent,
    classify_provider_failure,
    provider_failure_event_from_metadata,
)
from moonmind.workflows.temporal.artifacts import (
    ArtifactAccessContext,
    ArtifactTransactionOwnership,
    TemporalArtifactReadbackError,
    TemporalArtifactUnavailableError,
    TemporalArtifactValidationError,
)

_LOGGER = logging.getLogger(__name__)
_CHECKPOINT_LOCK_RETRY_DELAYS = (0.25, 0.5, 1.0, 2.0)

_MAX_OMNIGENT_HARVEST_ITEMS = 100
_MAX_OMNIGENT_CONTENT_BYTES = 10 * 1024 * 1024
# What one harvest downloads of all file contents and diffs, refused ones included.
_MAX_OMNIGENT_HARVEST_BYTES = 256 * 1024 * 1024
# Stock session snapshots carry only this many of the most recent items.
OMNIGENT_SNAPSHOT_ITEM_LIMIT = 100
_MAX_OMNIGENT_TRANSCRIPT_PAGES = 10
# Saved with a transcript: why its oldest items are missing, or null if none are.
TRANSCRIPT_GAP_KEY = "moonmindTranscriptGap"
TRANSCRIPT_UNVERIFIED = "transcript_unverified"
# The parts of a session that Omnigent leaves unknown when a read skips usage.
_SESSION_USAGE_FIELDS = ("total_cost_usd", "usage_by_model", "usage_included")
_MAX_OMNIGENT_CHILD_SESSIONS = 1000
_MAX_OMNIGENT_PREVIEW_BYTES = 256 * 1024
_OMNIGENT_HARVEST_TIMEOUT_SECONDS = 30
_OMNIGENT_HARVEST_MAX_ATTEMPTS = 3
# Larger artifacts are read in pieces. A sealed journal chunk is smaller; only
# the journals that a deployment consolidated reach this size.
_WHOLE_READ_MAX_BYTES = 10 * 1024 * 1024
_READ_PIECE_BYTES = 1024 * 1024
_CAPTURE_MANIFEST_SCHEMA_VERSION = "moonmind.omnigent.capture_manifest.v1"
_RESOURCE_PROJECTION_SCHEMA_VERSION = "moonmind.omnigent.resource_projection.v1"
_GATEWAY_PRINCIPAL = "service:omnigent-generic-host"


class OmnigentContractError(RuntimeError):
    """Raised when Omnigent emits an unsupported adapter contract value."""


class OmnigentArtifactError(RuntimeError):
    """Raised when Omnigent artifact evidence cannot be read or written."""


class _HarvestLimitExceeded(RuntimeError):
    """Says which harvest limit leaves a resource out."""


async def link_verified_execution_plan_inputs(
    *,
    session_factory,
    plan,
    binding,
    workflow_id: str,
    run_id: str,
    access: ArtifactAccessContext,
    namespace: str = "default",
    planning_parameters: Mapping[str, Any] | None = None,
) -> tuple[str, ...]:
    """Own one standalone transaction for an Activity's verified input closure."""
    async with session_factory() as session:
        try:
            linked = await link_verified_execution_plan_inputs_in_session(
                session=session,
                plan=plan,
                binding=binding,
                workflow_id=workflow_id,
                run_id=run_id,
                access=access,
                namespace=namespace,
                planning_parameters=planning_parameters,
            )
            await session.commit()
            return linked
        except BaseException as primary:
            try:
                await session.rollback()
            except BaseException as cleanup:
                primary.add_note(
                    f"Artifact admission rollback also failed: {type(cleanup).__name__}"
                )
            raise


async def link_verified_execution_plan_inputs_in_session(
    *,
    session,
    plan,
    binding,
    workflow_id: str,
    run_id: str,
    access: ArtifactAccessContext,
    namespace: str = "default",
    planning_parameters: Mapping[str, Any] | None = None,
) -> tuple[str, ...]:
    """Stage verified grants in the application-owned admission transaction."""
    from moonmind.omnigent.harness_platform.execution_plan import (
        verify_execution_plan_envelope,
    )
    from moonmind.workflows.temporal.artifacts import (
        ArtifactTransactionOwnership,
        TemporalArtifactNotFoundError,
        TemporalArtifactRepository,
        TemporalArtifactService,
    )

    access = ArtifactAccessContext.require(access)
    plan = verify_execution_plan_envelope(
        plan.model_dump(mode="json", by_alias=True)
        if hasattr(plan, "model_dump")
        else plan
    )
    if not workflow_id or not run_id:
        raise OmnigentArtifactError(
            "plan input delegation requires a concrete execution"
        )
    if binding is not None and (
        binding.plan_ref != plan.planRef
        or binding.plan_digest != "sha256:" + plan.planRef.rsplit(":", 1)[-1]
        or (
            plan.payload.authority is not None
            and (
                binding.task_input_snapshot_ref
                != plan.payload.authority.taskInputSnapshotRef
                or binding.task_input_snapshot_digest
                != plan.payload.authority.taskInputSnapshotDigest
            )
        )
    ):
        raise OmnigentArtifactError(
            "plan input delegation conflicts with admitted authority"
        )
    refs = _execution_plan_input_refs(plan, binding)
    repository = TemporalArtifactRepository(session)
    # Parameter-selected and freshly compiled plans have no compact binding;
    # their verified persisted envelope supplies the input closure. When
    # present, the compact plan artifact pointer is validated before attaching
    # any execution grant. A wrong pointer must not expose an unrelated blob
    # while the subsequent plan comparison reports the mismatch.
    if binding is not None:
        plan_artifact = await repository.get_artifact(
            TemporalOmnigentArtifactGateway._artifact_id(binding.plan_artifact_ref)
        )
        expected_digest = hashlib.sha256(
            json.dumps(
                plan.model_dump(mode="json", by_alias=True),
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            ).encode("utf-8")
        ).hexdigest()
        if (
            plan_artifact.sha256 != expected_digest
            or (plan_artifact.metadata_json or {}).get("artifact_class")
            != "omnigent.execution_plan"
        ):
            raise OmnigentArtifactError(
                "plan artifact pointer conflicts with verified execution authority"
            )
    admission = plan.payload.admissionAuthority
    if admission is not None and admission.admissionMode == "strict":
        support_ref = admission.supportEvidenceRef
        try:
            support_artifact = await repository.get_artifact(
                TemporalOmnigentArtifactGateway._artifact_id(support_ref)
            )
        except (TemporalArtifactNotFoundError, OmnigentArtifactError):
            # The validator owns unavailable-certificate handling,
            # including ordinary reissue of retained pre-upgrade strict
            # authority. Missing/undecodable artifacts receive no grant.
            refs.discard(support_ref)
        else:
            if (
                support_artifact.sha256
                != admission.supportEvidenceDigest.removeprefix("sha256:")
                or (support_artifact.metadata_json or {}).get("artifact_class")
                != "omnigent.execution_support_evidence"
            ):
                raise OmnigentArtifactError(
                    "support evidence pointer conflicts with verified execution authority"
                )
    service = TemporalArtifactService(
        repository, transaction_ownership=ArtifactTransactionOwnership.CALLER
    )
    frozen_refs, attachments, input_access = await _frozen_planning_input_refs(
        repository,
        service,
        plan=plan,
        binding=binding,
        planning_parameters=planning_parameters,
        access=access._with_verified_inputs(_artifact_ids(refs)),
    )
    if binding is not None:
        closure = await ensure_verified_execution_plan_dependencies(
            artifacts=service,
            repository=repository,
            plan=plan,
            binding=binding,
            access=input_access,
            planning_parameters=planning_parameters,
            admitted_step_plans=(
                (planning_parameters or {}).get("omnigentStepExecutionPlans")
                if plan.payload.logicalStepPlans
                else None
            ),
        )
        linked_ids = {entry.artifact_id for entry in closure.dependencies}
        linked_ids.add(
            TemporalOmnigentArtifactGateway._artifact_id(binding.plan_artifact_ref)
        )
        manifest_id = _skill_manifest_id(plan)
        if manifest_id is not None:
            manifest = await repository.get_artifact(manifest_id)
            await service._assert_artifact_raw_access(
                manifest, access=ArtifactAccessContext.for_execution(workflow_id)
            )
        # Labels never expand the sealed input set or restore unavailable evidence.
        attachments = {
            key: value for key, value in attachments.items() if key in linked_ids
        }
    else:
        # Parameter-selected historical plans have no artifact-root binding yet.
        refs.update(frozen_refs)
        linked_ids = _artifact_ids(refs)
        manifest_id = _skill_manifest_id(plan)
        if manifest_id is not None:
            manifest_digest = plan.payload.resolvedSkills.get("resolvedSkillSetDigest")
            if not manifest_digest:
                raise OmnigentArtifactError("admitted Skill manifest lacks its digest")
            linked_ids.update(
                await _skill_content_ids(
                    service,
                    manifest_id,
                    workflow_id=workflow_id,
                    access=input_access,
                    expected_digest=manifest_digest,
                )
            )

    # Frozen input admission and retention closure are different boundaries.
    # Delegate raw bytes only for the exact selected direct inputs, using the
    # existing caller's current rights. Ordinary closure links remain metadata.
    from api_service.db.models import TemporalArtifactRedactionLevel

    restricted_ids = set()
    for artifact_id in sorted(_artifact_ids(refs | frozen_refs)):
        artifact = await repository.get_artifact(artifact_id)
        if (
            artifact.redaction_level is TemporalArtifactRedactionLevel.RESTRICTED
            and await service._artifact_raw_access_allowed(artifact, access=input_access)
        ):
            restricted_ids.add(artifact_id)
    if restricted_ids:
        await service.delegate_read_access(
            artifact_ids=restricted_ids, workflow_id=workflow_id,
            namespace=namespace, access=input_access,
        )

    async def link(artifact_id: str) -> None:
        await _link_execution_input(
            repository,
            artifact_id,
            workflow_id=workflow_id,
            run_id=run_id,
            namespace=namespace,
        )

    for artifact_id in sorted(linked_ids):
        await link(artifact_id)
    for artifact_id, label in sorted(attachments.items()):
        await _link_execution_input(
            repository,
            artifact_id,
            workflow_id=workflow_id,
            run_id=run_id,
            namespace=namespace,
            link_type="input.attachment",
            label=label,
        )
    return tuple(sorted(linked_ids))


async def _link_execution_input(
    repository,
    artifact_id: str,
    *,
    workflow_id: str,
    run_id: str,
    namespace: str = "default",
    link_type: str = "input.execution_plan",
    label: str | None = None,
) -> None:
    """Grant one execution read access to an input it was admitted to use."""
    from moonmind.workflows.temporal.artifacts import (
        ArtifactTransactionOwnership,
        ExecutionRef,
        TemporalArtifactService,
    )

    # Readiness polls and Activity retries reuse this same grant. Serialize
    # the check/insert through the artifact row so concurrent admissions
    # cannot append duplicate links on PostgreSQL either.
    await repository.get_artifact_for_update(artifact_id)
    if any(
        link.namespace == namespace
        and link.workflow_id == workflow_id
        and link.run_id == run_id
        and link.link_type == link_type
        for link in await repository.list_links(artifact_id)
    ):
        return
    await TemporalArtifactService(
        repository, transaction_ownership=ArtifactTransactionOwnership.CALLER
    ).link_artifact(
        artifact_id=artifact_id,
        principal=_GATEWAY_PRINCIPAL,
        execution_ref=ExecutionRef(
            namespace=namespace,
            workflow_id=workflow_id,
            run_id=run_id,
            link_type=link_type,
            label=label,
        ),
    )


async def ensure_verified_execution_plan_dependencies(
    *,
    artifacts,
    plan,
    binding,
    access: ArtifactAccessContext,
    repository=None,
    planning_parameters: Mapping[str, Any] | None = None,
    admitted_step_plans: Mapping[str, Any] | None = None,
):
    """Seal original plan inputs once; completed closures never use legacy decoding.

    The caller supplies the already verified immutable plan/binding, not mutable
    current Skill definitions or workflow projections. This is also the bounded
    historical decoder used by schedule migration and original-start recovery.
    """
    from moonmind.omnigent.harness_platform.execution_plan import (
        logical_step_plan_digests,
        verify_execution_plan_envelope,
    )
    from moonmind.schemas.agent_runtime_models import OmnigentExecutionPlanBinding
    from moonmind.workflows.temporal.artifacts import (
        ArtifactDependency,
        TemporalArtifactNotFoundError,
        TemporalArtifactStateError,
    )

    plan = verify_execution_plan_envelope(
        plan.model_dump(mode="json", by_alias=True)
        if hasattr(plan, "model_dump")
        else plan
    )
    if (
        binding is None
        or binding.plan_ref != plan.planRef
        or (binding.plan_digest != "sha256:" + plan.planRef.rsplit(":", 1)[-1])
    ):
        raise OmnigentArtifactError("dependency closure requires verified plan binding")
    root_id = TemporalOmnigentArtifactGateway._artifact_id(binding.plan_artifact_ref)
    expected_body = json.dumps(
        plan.model_dump(mode="json", by_alias=True),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    refs = _execution_plan_input_refs(plan, binding, include_support_evidence=False)
    admission = plan.payload.admissionAuthority
    support_id = None
    if admission is not None and admission.admissionMode == "strict":
        try:
            support_id = TemporalOmnigentArtifactGateway._artifact_id(
                admission.supportEvidenceRef
            )
        except OmnigentArtifactError:
            # An undecodable historical certificate names no artifact to retain
            # or grant. The admission validator still decides whether ordinary
            # reissue is allowed; required plan inputs remain strictly decoded.
            pass
        else:
            refs.add(admission.supportEvidenceRef)
    proof_access = access._with_verified_inputs(_artifact_ids(refs))
    root, body = await artifacts.read(artifact_id=root_id, access=proof_access)
    if (
        body != expected_body
        or root.sha256 != hashlib.sha256(expected_body).hexdigest()
    ):
        raise OmnigentArtifactError(
            "plan artifact pointer conflicts with verified execution authority"
        )
    sealed = await artifacts.dependency_proof(root_artifact_id=root_id, access=proof_access)
    if sealed is not None:
        proof_access = proof_access._with_verified_inputs(
            entry.artifact_id for entry in sealed
        )
    existing = await artifacts.verified_dependencies(
        root_artifact_id=root_id, access=proof_access
    )
    if admitted_step_plans is not None or existing is None:
        if logical_step_plan_digests(admitted_step_plans) != (
            plan.payload.logicalStepPlans or {}
        ):
            raise OmnigentArtifactError(
                "logical step plan authority conflicts with the root dependency closure"
            )
    if existing is not None:
        return existing
    frozen_refs, attachments, input_access = await _frozen_planning_input_refs(
        repository,
        artifacts,
        plan=plan,
        binding=binding,
        planning_parameters=planning_parameters,
        access=proof_access,
    )
    refs.update(frozen_refs)
    manifest_id = _skill_manifest_id(plan)
    content_digests = {}
    if manifest_id is not None:
        manifest_digest = plan.payload.resolvedSkills.get("resolvedSkillSetDigest")
        if not manifest_digest:
            raise OmnigentArtifactError("admitted Skill manifest lacks its digest")
        content_digests = await _skill_content_digests(
            artifacts,
            manifest_id,
            access=input_access,
            expected_digest=manifest_digest,
        )
        refs.update(content_digests)
    for parameters in (admitted_step_plans or {}).values():
        step_binding = OmnigentExecutionPlanBinding.model_validate(
            parameters["omnigentExecutionPlan"]
        )
        step_artifact_id = TemporalOmnigentArtifactGateway._artifact_id(
            step_binding.plan_artifact_ref
        )
        step_access = input_access._with_verified_inputs({step_artifact_id})
        _artifact, step_body = await artifacts.read(
            artifact_id=step_artifact_id, access=step_access
        )
        step_closure = await ensure_verified_execution_plan_dependencies(
            artifacts=artifacts,
            repository=repository,
            plan=json.loads(step_body),
            binding=step_binding,
            access=step_access,
            admitted_step_plans=parameters.get("omnigentStepExecutionPlans"),
        )
        # The artifact owner flattens each verified child closure and preserves
        # optional evidence. A saved root must retain these exact step inputs.
        refs.add(step_artifact_id)
        content_digests[step_artifact_id] = hashlib.sha256(step_body).hexdigest()
        input_access = step_access._with_verified_inputs(
            entry.artifact_id for entry in step_closure.dependencies
        )
    for ref, digest in (
        (binding.task_input_snapshot_ref, binding.task_input_snapshot_digest),
        (
            (plan.payload.resolvedTools.get("initialRepositorySource") or {}).get(
                "artifactRef"
            ),
            (plan.payload.resolvedTools.get("initialRepositorySource") or {}).get(
                "contentDigest"
            ),
        ),
        (plan.payload.policySnapshotRef, plan.payload.policySnapshotDigest),
        (
            plan.payload.effectiveLaunchSnapshotRef,
            plan.payload.effectiveLaunchSnapshotDigest,
        ),
        *(
            (
                entry["artifactRef"],
                entry["snapshotRef"].removeprefix("repository-access-snapshot:"),
            )
            for entry in plan.payload.resolvedTools.get("repositoryAccess", {}).values()
        ),
    ):
        if ref and digest and _artifact_ids({ref}):
            artifact_id = TemporalOmnigentArtifactGateway._artifact_id(ref)
            digest = digest.removeprefix("sha256:")
            if (
                artifact_id in content_digests
                and content_digests[artifact_id] != digest
            ):
                raise OmnigentArtifactError(
                    "execution input has conflicting original digests"
                )
            content_digests[artifact_id] = digest
    ids = _artifact_ids(refs) - {root_id}
    # These IDs came only from verified immutable plan/snapshot/Skill bytes.
    # The access context retains all execution restricted-byte policy.
    input_access = input_access._with_verified_inputs(ids)
    dependencies = []
    if support_id is not None:
        content_digests[support_id] = admission.supportEvidenceDigest.removeprefix(
            "sha256:"
        )
    for artifact_id in sorted(ids):
        try:
            artifact, _links, _pinned, _policy = await artifacts.get_metadata(
                artifact_id=artifact_id, access=input_access
            )
        except (TemporalArtifactNotFoundError, TemporalArtifactStateError):
            if artifact_id != support_id:
                raise
            dependencies.append(
                ArtifactDependency(
                    artifact_id=artifact_id,
                    sha256=admission.supportEvidenceDigest.removeprefix("sha256:"),
                    required=False,
                    role="evidence.support",
                )
            )
            continue
        # The closure owner verifies exact storage bytes internally without
        # granting restricted raw content to the prospective execution.
        dependencies.append(
            ArtifactDependency(
                artifact_id=artifact_id,
                sha256=content_digests.get(artifact_id, artifact.sha256),
                required=artifact_id != support_id,
                role=(
                    "input.attachment"
                    if artifact_id in attachments
                    else "input.execution_plan"
                ),
            )
        )
    return await artifacts.record_verified_dependencies(
        root_artifact_id=root_id,
        dependencies=dependencies,
        access=input_access,
    )


async def read_frozen_task_input_snapshot(
    service,
    *,
    snapshot_ref: str,
    snapshot_digest: str,
    access: ArtifactAccessContext,
):
    """Read a plan-admitted snapshot, checking stored and actual byte digests.

    The caller supplies references from verified immutable plan authority,
    never a replacement chosen from mutable runtime parameters.
    """
    snapshot_id = TemporalOmnigentArtifactGateway._artifact_id(snapshot_ref)
    from moonmind.workflows.temporal.artifacts import TemporalArtifactError

    try:
        snapshot_artifact, body = await service.read(
            artifact_id=snapshot_id, access=access._with_verified_inputs((snapshot_id,))
        )
    except TemporalArtifactError as exc:
        raise OmnigentArtifactError(
            f"frozen task-input snapshot cannot be read: {exc}"
        ) from exc
    expected_digest = snapshot_digest.removeprefix("sha256:")
    if snapshot_artifact.sha256 != expected_digest:
        raise OmnigentArtifactError("frozen task-input snapshot authority mismatch")
    if (
        str(getattr(snapshot_artifact.status, "value", snapshot_artifact.status))
        != "complete"
    ):
        from moonmind.workflows.temporal.artifacts import TemporalArtifactStateError

        raise TemporalArtifactStateError("frozen task-input snapshot is not readable")
    if hashlib.sha256(body).hexdigest() != expected_digest:
        raise OmnigentArtifactError("frozen task-input snapshot digest mismatch")
    try:
        return json.loads(body)
    except (ValueError, UnicodeDecodeError) as exc:
        raise OmnigentArtifactError("frozen task-input snapshot is invalid") from exc


async def _frozen_planning_input_refs(
    repository,
    service,
    *,
    plan,
    binding,
    planning_parameters,
    access: ArtifactAccessContext,
) -> tuple[set[str], dict[str, str | None], ArtifactAccessContext]:
    """Delegate saved planning inputs through their immutable admission proof.

    A plan's snapshot is authority for the saved input/plan pointers, rather
    than a caller's current parameters or the artifact's human provenance.
    Validate the frozen planning pointers before creating their links.
    """
    authority = plan.payload.authority
    if authority is None:
        if planning_parameters is not None:
            raise OmnigentArtifactError(
                "scheduled planning lacks frozen input authority"
            )
        if binding is None:
            return set(), {}, access
        # Retained compact plans predate the embedded authority document; their
        # admitted binding still pins the original input bytes and read scope.
        snapshot_ref = binding.task_input_snapshot_ref
        snapshot_digest = binding.task_input_snapshot_digest
    else:
        snapshot_ref = authority.taskInputSnapshotRef
        snapshot_digest = authority.taskInputSnapshotDigest
    frozen = await read_frozen_task_input_snapshot(
        service, snapshot_ref=snapshot_ref, snapshot_digest=snapshot_digest,
        access=access,
    )
    source = frozen.get("source") if isinstance(frozen, dict) else None
    if not isinstance(source, dict):
        if planning_parameters is not None:
            raise OmnigentArtifactError("scheduled planning lacks a schedule snapshot")
        return set(), {}, access
    scheduled = source.get("kind") == "schedule"
    target = frozen.get("target") if scheduled else frozen.get("draft")
    if not isinstance(target, dict):
        if scheduled or planning_parameters is not None:
            raise OmnigentArtifactError("schedule snapshot lacks its frozen target")
        return set(), {}, access
    if scheduled and not str(source.get("definitionId") or "").strip():
        raise OmnigentArtifactError("schedule snapshot lacks definition authority")
    if planning_parameters is not None:
        if not scheduled:
            raise OmnigentArtifactError("scheduled planning lacks a schedule snapshot")
        definition_id = str(source["definitionId"]).strip()

        system = planning_parameters.get("system")
        recurrence = system.get("recurrence") if isinstance(system, Mapping) else None
        if (
            not isinstance(recurrence, Mapping)
            or str(recurrence.get("definitionId") or "") != definition_id
        ):
            raise OmnigentArtifactError(
                "scheduled recurrence conflicts with frozen input authority"
            )
        for key in ("inputArtifactRef", "planArtifactRef"):
            supplied = planning_parameters.get(key)
            if supplied is not None and supplied != target.get(key):
                raise OmnigentArtifactError(
                    "scheduled planning input conflicts with frozen input authority"
                )
    refs = {
        str(target[key])
        for key in ("inputArtifactRef", "planArtifactRef")
        if target.get(key)
    }
    raw_attachments = frozen.get("attachmentRefs", [])
    if not isinstance(raw_attachments, list):
        raise OmnigentArtifactError("frozen task-input attachments are invalid")
    attachments = {}
    for attachment in raw_attachments:
        if not isinstance(attachment, Mapping) or not isinstance(
            attachment.get("artifactId"), str
        ):
            raise OmnigentArtifactError("frozen task-input attachment is invalid")
        artifact_id = TemporalOmnigentArtifactGateway._artifact_id(
            attachment["artifactId"]
        )
        attachments[artifact_id] = str(attachment.get("filename") or "").strip() or None
        refs.add(artifact_id)
    for artifact_id in sorted(_artifact_ids(refs)):
        # The verified persisted input context admits these exact references.
        # Metadata admission does not grant restricted bytes to an execution;
        # its eventual byte read still crosses the shared raw-access gate.
        if access.is_operator:
            # Initial HTTP admission carries the real operator proof. Validate
            # its current raw permission before it can delegate a selected ref.
            await service.read(artifact_id=artifact_id, access=access)
            continue
        artifact, _links, _pinned, _policy = await service.get_metadata(
            artifact_id=artifact_id,
            access=access._with_verified_inputs(_artifact_ids(refs)),
        )
        service._assert_not_quarantined(artifact)
        if str(getattr(artifact.status, "value", artifact.status)) != "complete":
            raise OmnigentArtifactError("frozen input artifact is not readable")
    return refs, attachments, access._with_verified_inputs(_artifact_ids(refs))


def _execution_plan_input_refs(
    plan, binding, *, include_support_evidence: bool = True
) -> set[str]:
    """Every artifact-backed input a verified plan admits for one execution."""

    authority = plan.payload.authority
    return {
        str(ref)
        for ref in (
            binding.plan_artifact_ref if binding is not None else None,
            (
                binding.task_input_snapshot_ref
                if binding is not None
                else getattr(authority, "taskInputSnapshotRef", None)
            ),
            plan.payload.agentProfileSnapshotRef,
            (
                plan.payload.providerConfigurationSnapshot.artifactRef
                if getattr(plan.payload, "providerConfigurationSnapshot", None)
                is not None
                else None
            ),
            plan.payload.policySnapshotRef,
            plan.payload.effectiveLaunchSnapshotRef,
            (
                plan.payload.admissionAuthority.supportEvidenceRef
                if include_support_evidence
                and plan.payload.admissionAuthority is not None
                and plan.payload.admissionAuthority.admissionMode == "strict"
                else None
            ),
            plan.payload.resolvedSkills.get("resolvedSkillSetRef"),
            (plan.payload.resolvedTools.get("initialRepositorySource") or {}).get(
                "artifactRef"
            ),
            *(
                access["artifactRef"]
                for access in plan.payload.resolvedTools.get(
                    "repositoryAccess", {}
                ).values()
            ),
        )
        if ref
    }


def _artifact_ids(refs, *, strict: bool = True) -> set[str]:
    # Historical non-artifact policy refs are not artifact authority. Admission
    # rejects a malformed artifact ref; a reader ignores it, since it cannot
    # name a readable artifact.
    ids = set()
    for ref in refs:
        if not str(ref).startswith(("artifact:", "art_")):
            continue
        try:
            ids.add(TemporalOmnigentArtifactGateway._artifact_id(ref))
        except OmnigentArtifactError:
            if strict:
                raise
    return ids


def _skill_manifest_id(plan, *, strict: bool = True) -> str | None:
    ids = _artifact_ids(
        {plan.payload.resolvedSkills.get("resolvedSkillSetRef") or ""}, strict=strict
    )
    return next(iter(ids), None)


async def _skill_content_digests(
    service,
    manifest_id: str,
    *,
    workflow_id: str | None = None,
    access: ArtifactAccessContext,
    expected_digest: str | None = None,
):
    """Content refs named by an admitted, immutable resolved Skill manifest."""

    _artifact, payload = await service.read(
        artifact_id=manifest_id,
        access=access,
    )
    if workflow_id is not None:
        # Original-input authority permits discovery, but may not relax the
        # prospective execution's raw-byte protection.
        await service._assert_artifact_raw_access(
            _artifact, access=ArtifactAccessContext.for_execution(workflow_id)
        )
    if hashlib.sha256(payload).hexdigest() != _artifact.sha256:
        raise OmnigentArtifactError("admitted Skill manifest byte integrity mismatch")
    try:
        manifest = json.loads(payload.decode("utf-8"))
        skills = manifest.get("skills") or []
    except (UnicodeDecodeError, ValueError, AttributeError) as exc:
        raise OmnigentArtifactError(
            "admitted Skill manifest is not a resolved Skill set"
        ) from exc
    if expected_digest is not None:
        canonical = json.dumps(
            manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
        if "sha256:" + hashlib.sha256(canonical).hexdigest() != expected_digest:
            raise OmnigentArtifactError("admitted Skill manifest digest mismatch")
    digests = {}
    for skill in skills:
        if not isinstance(skill, dict) or not skill.get("content_ref"):
            continue
        artifact_id = TemporalOmnigentArtifactGateway._artifact_id(
            str(skill["content_ref"])
        )
        digest = str(skill.get("content_digest") or "").removeprefix("sha256:")
        if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
            raise OmnigentArtifactError(
                "admitted Skill content lacks immutable digest evidence"
            )
        if artifact_id in digests and digests[artifact_id] != digest:
            raise OmnigentArtifactError(
                "admitted Skill content has conflicting digests"
            )
        digests[artifact_id] = digest
    return digests


async def _skill_content_ids(service, manifest_id, **kwargs):
    """Historical reference adapter for callers not yet carrying a sealed root."""
    return set(await _skill_content_digests(service, manifest_id, **kwargs))


@dataclass(slots=True)
class OmnigentCaptureBundle:
    """MoonMind artifact refs captured for one Omnigent session."""

    output_refs: list[str] = field(default_factory=list)
    diagnostics_ref: str = ""
    capture_manifest_ref: str = ""
    external_state_ref: str = ""
    metadata_refs: dict[str, str] = field(default_factory=dict)
    optional_harvest_failed: bool = False
    resource_harvest_failure_class: str | None = None
    resource_projection: dict[str, Any] = field(default_factory=dict)
    # Why the save cannot replace the provider's copy. ``None`` means nobody
    # checked, which never permits a deletion.
    missing_evidence: tuple[str, ...] | None = None
    last_item_id: str | None = None


class OmnigentArtifactGateway:
    """Minimal artifact boundary needed by the Omnigent activity."""

    def with_retention(self, days: int) -> "OmnigentArtifactGateway":
        """Return a gateway whose new artifacts are kept for ``days``.

        A store that never expires artifacts has nothing to change.
        """
        return self

    async def write_json(
        self,
        *,
        request: AgentExecutionRequest,
        name: str,
        payload: Any,
        link_type: str,
    ) -> str:
        raise NotImplementedError

    async def write_text(
        self,
        *,
        request: AgentExecutionRequest,
        name: str,
        payload: str,
        link_type: str,
        content_type: str = "text/plain",
    ) -> str:
        raise NotImplementedError

    async def write_bytes(
        self,
        *,
        request: AgentExecutionRequest,
        name: str,
        payload: bytes,
        link_type: str,
        content_type: str = "application/octet-stream",
    ) -> str:
        raise NotImplementedError

    async def write_pieces(
        self,
        *,
        request: AgentExecutionRequest,
        name: str,
        pieces: AsyncIterator[str],
        link_type: str,
        content_type: str = "text/plain",
    ) -> str:
        """Write one artifact from text that arrives in pieces.

        Only a store that can upload in parts saves memory by it.
        """
        return await self.write_text(
            request=request,
            name=name,
            payload="".join([piece async for piece in pieces]),
            link_type=link_type,
            content_type=content_type,
        )

    async def read_text(self, artifact_ref: str) -> str:
        raise NotImplementedError

    async def read_bytes(self, artifact_ref: str) -> bytes:
        return (await self.read_text(artifact_ref)).encode("utf-8")

    async def read_pieces(self, artifact_ref: str) -> AsyncIterator[bytes]:
        """Read one artifact without holding a large one whole."""
        yield await self.read_bytes(artifact_ref)

    async def read_as_workflow(self, artifact_ref: str, *, workflow_id: str) -> bytes:
        """Read with only the access that workflow's own history readers have."""
        return await self.read_bytes(artifact_ref)

    async def read_codex_seed_checkpoint(self, artifact_ref: str, *, request):
        body = await self.read_bytes(artifact_ref)
        from moonmind.schemas.temporal_models import StepExecutionCheckpointModel
        checkpoint = StepExecutionCheckpointModel.model_validate_json(body)
        return body, await self.read_bytes(checkpoint.plan_ref)

    async def read_repository_access_snapshot(
        self, artifact_ref: str, *, request: AgentExecutionRequest
    ) -> bytes:
        """Read admitted repository metadata through the gateway's authority."""
        return await self.read_bytes(artifact_ref)

    async def read_admitted_input(
        self, artifact_ref: str, *, request: AgentExecutionRequest
    ) -> bytes:
        """Read one input admitted by the request's execution plan."""
        return await self.read_bytes(artifact_ref)

    async def read_requested_skill_snapshot(
        self, artifact_ref: str, *, request: AgentExecutionRequest
    ) -> bytes:
        """Read the request's resolved Skill manifest before planning."""
        return await self.read_bytes(artifact_ref)

    async def read_selected_agent_source(
        self, artifact_ref: str, *, request: AgentExecutionRequest
    ) -> bytes:
        """Read the source selected by a verified immutable Agent Profile."""
        return await self.read_bytes(artifact_ref)

    async def admit_execution_plan_inputs(self, *, request, plan) -> None:
        """Local gateways already own their readable input references."""

    async def restore_checkpoint(self, *, restore_request, authority_root):
        raise OmnigentArtifactError("This artifact gateway does not provide durable checkpoint restoration")


class TemporalOmnigentArtifactGateway(OmnigentArtifactGateway):
    """Persist generic-host evidence through MoonMind's durable artifact store."""

    # Successful evidence.recovery writes for these kinds include a locked
    # remote comparison and a committed dependency seal, including on retry.
    verified_checkpoint_kinds = frozenset(
        {
            "checkpoint_archive",
            "checkpoint_manifest",
            "checkpoint_history",
            "checkpoint_index",
            "checkpoint_patch",
            "step_execution_checkpoint",
        }
    )

    def __init__(
        self,
        session_factory: Any,
        *,
        principal: str = _GATEWAY_PRINCIPAL,
        access: ArtifactAccessContext | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._principal = principal
        self._read_access = (
            ArtifactAccessContext.require(access) if access is not None else None
        )
        self._retention_days: int | None = None

    def with_retention(self, days: int) -> "TemporalOmnigentArtifactGateway":
        bounded = copy.copy(self)
        bounded._retention_days = days
        return bounded

    async def admit_execution_plan_inputs(self, *, request, plan) -> None:
        identity = request.step_execution
        if identity is None:
            raise OmnigentArtifactError(
                "repository plan delegation requires Step Execution authority"
            )
        binding = request.omnigent_execution_plan or identity.omnigent_execution_plan
        if binding is None:
            # Non-compact dispatch still selects a persisted plan through the
            # trusted workflow request. Prove that exact envelope before grants;
            # an absent binding is not permission to admit a different plan.
            _identity, _binding, persisted = await self._admitted_plan(
                request, noun="plan input delegation"
            )
            if persisted != plan:
                raise OmnigentArtifactError(
                    "plan input delegation conflicts with persisted request authority"
                )
        await link_verified_execution_plan_inputs(
            session_factory=self._session_factory,
            plan=plan,
            binding=binding,
            workflow_id=identity.workflow_id,
            run_id=identity.run_id,
            namespace=self._execution_namespace(),
            access=ArtifactAccessContext.for_execution(
                identity.workflow_id, principal=self._principal
            ),
        )

    @staticmethod
    def _artifact_id(artifact_ref: str) -> str:
        value = str(artifact_ref or "").strip()
        if value.startswith("artifact:"):
            value = value.removeprefix("artifact:")
        if value.startswith("//"):
            value = value.removeprefix("//")
        if not value.startswith("art_"):
            raise OmnigentArtifactError(
                f"Unsupported durable artifact ref: {artifact_ref}"
            )
        return value

    @staticmethod
    def _execution_namespace() -> str:
        from temporalio import activity
        from moonmind.config.settings import settings

        if activity.in_activity():
            return activity.info().namespace
        return settings.temporal.namespace

    @staticmethod
    def _execution_link(
        request: AgentExecutionRequest,
        *,
        name: str,
        link_type: str,
    ) -> Any | None:
        if request.step_execution is None:
            return None
        from moonmind.workflows.temporal.artifacts import ExecutionRef

        return ExecutionRef(
            namespace=TemporalOmnigentArtifactGateway._execution_namespace(),
            workflow_id=request.step_execution.workflow_id,
            run_id=request.step_execution.run_id,
            link_type=link_type,
            label=_safe_artifact_name(name),
            created_by_activity_type="integration.omnigent.execute",
        )

    async def write_json(
        self,
        *,
        request: AgentExecutionRequest,
        name: str,
        payload: Any,
        link_type: str,
    ) -> str:
        body = (
            json.dumps(payload, indent=2, sort_keys=True, default=str) + "\n"
        ).encode("utf-8")
        return await self.write_bytes(
            request=request,
            name=name,
            payload=body,
            link_type=link_type,
            content_type="application/json",
        )

    async def write_text(
        self,
        *,
        request: AgentExecutionRequest,
        name: str,
        payload: str,
        link_type: str,
        content_type: str = "text/plain",
    ) -> str:
        return await self.write_bytes(
            request=request,
            name=name,
            payload=payload.encode("utf-8"),
            link_type=link_type,
            content_type=content_type,
        )

    async def write_bytes(
        self,
        *,
        request: AgentExecutionRequest,
        name: str,
        payload: bytes,
        link_type: str,
        content_type: str = "application/octet-stream",
    ) -> str:
        # Sealing uses nonblocking locks to avoid deadlocks between closures.
        # Restart the whole owning transaction: retrying only seal would keep
        # earlier locks and unpublished links alive while another writer waits.
        for attempt in range(len(_CHECKPOINT_LOCK_RETRY_DELAYS) + 1):
            try:
                return await self._write_bytes_once(
                    request=request,
                    name=name,
                    payload=payload,
                    link_type=link_type,
                    content_type=content_type,
                )
            except TemporalArtifactReadbackError as exc:
                raise OmnigentArtifactError(str(exc)) from exc
            except TemporalArtifactUnavailableError as exc:
                if (
                    exc.dependency != "authority"
                    or exc.operation != "lock_dependencies"
                ):
                    raise
                _LOGGER.warning(
                    "Checkpoint dependency lock contention artifact_id=%s "
                    "operation=%s attempt=%d/%d",
                    exc.artifact_id,
                    exc.operation,
                    attempt + 1,
                    len(_CHECKPOINT_LOCK_RETRY_DELAYS) + 1,
                )
                if attempt == len(_CHECKPOINT_LOCK_RETRY_DELAYS):
                    raise
                # The failed session has closed and rolled back before sleep.
                # The identical bytes and existing-output reconciliation retain
                # progress without recapturing work or repeating provider turns.
                await asyncio.sleep(_CHECKPOINT_LOCK_RETRY_DELAYS[attempt])

    async def _write_bytes_once(
        self,
        *,
        request: AgentExecutionRequest,
        name: str,
        payload: bytes,
        link_type: str,
        content_type: str = "application/octet-stream",
    ) -> str:
        from moonmind.schemas.saved_work_models import (
            saved_work_artifact_dependencies,
            saved_work_artifact_metadata,
        )
        from moonmind.workflows.temporal.artifacts import (
            TemporalArtifactRepository,
            TemporalArtifactService,
        )

        saved_metadata = {}
        if (
            name == "saved_work_manifest"
            and content_type
            == "application/vnd.moonmind.saved-work-manifest+json;version=1"
        ):
            saved_metadata = {
                "artifact_kind": "saved_work_manifest",
                **saved_work_artifact_metadata("saved_work_manifest", payload),
            }
        checkpoint_kind = (
            name
            if link_type == "evidence.recovery"
            and name in self.verified_checkpoint_kinds
            else None
        )
        digest = hashlib.sha256(payload).hexdigest()
        execution_link = self._execution_link(request, name=name, link_type=link_type)
        async with self._session_factory() as session:
            service = TemporalArtifactService(
                TemporalArtifactRepository(session),
                transaction_ownership=(
                    ArtifactTransactionOwnership.CALLER
                    if saved_metadata or checkpoint_kind
                    else ArtifactTransactionOwnership.STANDALONE
                ),
            )
            if saved_metadata or checkpoint_kind:
                if execution_link is None:
                    raise OmnigentArtifactError(
                        "Saved work requires execution ownership"
                    )

                # Content-addressed storage alone still allocates logical rows.
                # Reconcile this execution's accepted object before creating
                # another row after a lost acknowledgement. Lookup/read errors
                # remain failures, never permission to duplicate an output.
                async def seal(root_id, *, link):
                    from moonmind.workflows.temporal.artifacts import (
                        ArtifactDependency,
                        ArtifactPublication,
                    )

                    access = ArtifactAccessContext.for_execution(
                        execution_link.workflow_id, principal=self._principal
                    )
                    entries = saved_work_artifact_dependencies(
                        "saved_work_manifest" if saved_metadata else checkpoint_kind,
                        payload,
                    )
                    for entry in entries:
                        if entry["required"] and entry["sha256"] is None:
                            metadata, *_ = await service.get_metadata(
                                artifact_id=entry["artifact_id"], access=access
                            )
                            entry["sha256"] = metadata.sha256
                    await service.record_verified_dependencies(
                        root_artifact_id=root_id,
                        dependencies=[ArtifactDependency(**entry) for entry in entries],
                        access=access,
                        publication=ArtifactPublication(
                            payload=payload,
                            read_access=self._read_access
                            or ArtifactAccessContext.for_service(self._principal),
                            link=link,
                        ),
                    )

                existing = await service.list_for_execution(
                    namespace=execution_link.namespace,
                    workflow_id=execution_link.workflow_id,
                    run_id=execution_link.run_id,
                    access=self._read_access
                    or ArtifactAccessContext.for_service(self._principal),
                    link_type=link_type,
                )
                for candidate in existing:
                    metadata = candidate.metadata_json or {}
                    same_kind = (
                        metadata.get("artifact_kind") == "saved_work_manifest"
                        if saved_metadata
                        else metadata.get("name") == name
                    )
                    if (
                        same_kind
                        and candidate.content_type == content_type
                        and candidate.sha256 == digest
                        and str(
                            getattr(candidate.status, "value", candidate.status)
                        ).lower()
                        == "complete"
                    ):
                        await seal(candidate.artifact_id, link=None)
                        await session.commit()
                        return f"artifact:{candidate.artifact_id}"
                # Stable part refs keep the index byte-identical when a save
                # resumes after its link committed but its acknowledgement was
                # lost. A new captured candidate still gets its own identity.
                # A saved-work index is an output only after its immutable
                # bytes are remotely readable. Interrupted uploads/readback
                # remain unlinked and cannot become a falsely complete save.
                (
                    completed,
                    _reused,
                ) = await service.put_content_addressed_payload_complete(
                    principal=self._principal,
                    payload=payload,
                    content_type=content_type,
                    scope=checkpoint_kind or "saved_work_manifest",
                    metadata_json=saved_metadata
                    or {
                        "artifact_type": "omnigent.generic_host_evidence",
                        "name": _safe_artifact_name(name),
                        "link_type": link_type,
                    },
                )
                await seal(completed.artifact_id, link=execution_link)
                await session.commit()
                return f"artifact:{completed.artifact_id}"
            artifact, _upload = await service.create(
                principal=self._principal,
                content_type=content_type,
                size_bytes=len(payload),
                sha256=digest,
                link=execution_link,
                retention_days=self._retention_days,
                metadata_json={
                    **self._evidence_metadata(request, name=name, link_type=link_type),
                    **saved_metadata,
                },
            )
            completed = await service.write_payload_complete(
                artifact_id=artifact.artifact_id,
                principal=self._principal,
                payload=payload,
                content_type=content_type,
            )
        return f"artifact:{completed.artifact_id}"

    async def write_pieces(
        self,
        *,
        request: AgentExecutionRequest,
        name: str,
        pieces: AsyncIterator[str],
        link_type: str,
        content_type: str = "text/plain",
    ) -> str:
        from moonmind.workflows.temporal.artifacts import (
            TemporalArtifactRepository,
            TemporalArtifactService,
        )

        async with self._session_factory() as session:
            completed = await TemporalArtifactService(
                TemporalArtifactRepository(session),
                transaction_ownership=ArtifactTransactionOwnership.STANDALONE,
            ).write_pieces_complete(
                principal=self._principal,
                pieces=(piece.encode("utf-8") async for piece in pieces),
                content_type=content_type,
                link=self._execution_link(request, name=name, link_type=link_type),
                retention_days=self._retention_days,
                metadata_json=self._evidence_metadata(
                    request, name=name, link_type=link_type
                ),
            )
        return f"artifact:{completed.artifact_id}"

    @staticmethod
    def _evidence_metadata(
        request: AgentExecutionRequest, *, name: str, link_type: str
    ) -> dict[str, str]:
        return {
            "artifact_type": "omnigent.generic_host_evidence",
            "name": _safe_artifact_name(name),
            "link_type": str(link_type)[:255],
            "correlation_id": str(request.correlation_id)[:255],
        }

    async def read_text(self, artifact_ref: str) -> str:
        return (await self.read_bytes(artifact_ref)).decode("utf-8")

    async def restore_checkpoint(
        self, *, restore_request, authority_root, access: ArtifactAccessContext,
        isolate_git: bool = False,
    ):
        from moonmind.schemas.checkpoint_restore_models import (
            ManagedWorkspaceRestoreRequest,
        )
        from moonmind.workflows.temporal.artifacts import (
            TemporalArtifactAuthorizationError,
            TemporalArtifactRepository,
            TemporalArtifactService,
        )
        from moonmind.workflows.temporal.runtime.checkpoint_restore import (
            ManagedCheckpointRestoreService,
        )

        request = (
            restore_request
            if isinstance(restore_request, ManagedWorkspaceRestoreRequest)
            else ManagedWorkspaceRestoreRequest.model_validate(restore_request)
        )
        access = ArtifactAccessContext.require(access)
        if (
            access.execution_principal
            != f"workflow:{request.recovery_identity.workflow_id}"
        ):
            raise TemporalArtifactAuthorizationError(
                "restore context differs from its admitted execution"
            )
        async with self._session_factory() as session:
            service = ManagedCheckpointRestoreService(
                authority_root=authority_root,
                isolate_git=isolate_git,
                artifact_service=TemporalArtifactService(
                    TemporalArtifactRepository(session),
                    transaction_ownership=ArtifactTransactionOwnership.STANDALONE,
                ),
            )
            return await service.restore(
                request,
                access=access,
            )

    async def read_bytes(self, artifact_ref: str) -> bytes:
        from moonmind.workflows.temporal.artifacts import (
            TemporalArtifactRepository,
            TemporalArtifactService,
        )

        async with self._session_factory() as session:
            service = TemporalArtifactService(
                TemporalArtifactRepository(session),
                transaction_ownership=ArtifactTransactionOwnership.STANDALONE,
            )
            _artifact, payload = await service.read(
                artifact_id=self._artifact_id(artifact_ref),
                access=self._read_access
                or ArtifactAccessContext.for_service(self._principal),
            )
        return payload

    async def read_pieces(self, artifact_ref: str) -> AsyncIterator[bytes]:
        from moonmind.workflows.temporal.artifacts import (
            TemporalArtifactRepository,
            TemporalArtifactService,
        )

        artifact_id = self._artifact_id(artifact_ref)
        chunks: Iterator[bytes] | None = None
        async with self._session_factory() as session:
            repository = TemporalArtifactRepository(session)
            artifact = await repository.get_artifact(artifact_id)
            if (artifact.size_bytes or 0) > _WHOLE_READ_MAX_BYTES:
                _artifact, chunks = await TemporalArtifactService(
                    repository,
                    transaction_ownership=ArtifactTransactionOwnership.STANDALONE,
                ).read_chunks(
                    artifact_id=artifact_id,
                    access=self._read_access
                    or ArtifactAccessContext.for_service(self._principal),
                    chunk_size=_READ_PIECE_BYTES,
                )
        if chunks is None:
            yield await self.read_bytes(artifact_ref)
            return
        try:
            while piece := await asyncio.to_thread(next, chunks, b""):
                yield piece
        finally:
            # A cancelled read is still running in its thread. It refuses to be
            # closed now, and is closed when the thread lets go of it.
            with suppress(ValueError):
                chunks.close()

    async def read_as_workflow(self, artifact_ref: str, *, workflow_id: str) -> bytes:
        return await self._read_for_execution(
            self._artifact_id(artifact_ref), workflow_id=workflow_id
        )

    async def _admitted_plan(self, request: AgentExecutionRequest, *, noun: str):
        """Return the Step Execution and its persisted, verified plan.

        The requested ref and the submitting principal are not read grants.
        The trusted dispatch/admission boundary links the verified plan inputs
        to the concrete execution before a reader consumes them.
        """
        from moonmind.omnigent.harness_platform.execution_plan import (
            verify_execution_plan_envelope,
        )
        from moonmind.omnigent.harness_platform.stores import DbExecutionPlanStore

        identity = request.step_execution
        if identity is None:
            raise OmnigentArtifactError(
                f"{noun} read requires Step Execution authority"
            )
        binding = request.omnigent_execution_plan or identity.omnigent_execution_plan
        plan_ref = (
            binding.plan_ref if binding else request.parameters.get("executionPlanRef")
        )
        if not plan_ref:
            raise OmnigentArtifactError(f"{noun} read requires its admitted plan")
        persisted = await DbExecutionPlanStore(self._session_factory).load(plan_ref)
        if persisted is None:
            raise OmnigentArtifactError(f"{noun} plan is unavailable")
        plan = verify_execution_plan_envelope(persisted)
        if binding and (
            binding.plan_digest != "sha256:" + plan.planRef.rsplit(":", 1)[-1]
            or (
                plan.payload.authority is not None
                and (
                    binding.task_input_snapshot_ref
                    != plan.payload.authority.taskInputSnapshotRef
                    or binding.task_input_snapshot_digest
                    != plan.payload.authority.taskInputSnapshotDigest
                )
            )
        ):
            raise OmnigentArtifactError(f"{noun} plan binding conflicts")
        authored_plan_ref = request.parameters.get("executionPlanRef")
        if authored_plan_ref and authored_plan_ref != plan.planRef:
            raise OmnigentArtifactError(f"{noun} request conflicts with its plan")
        return identity, binding, plan

    async def _read_for_execution(self, artifact_id: str, *, workflow_id: str) -> bytes:
        """Read with the execution's delegation after the caller checked scope.

        The service still requires the artifact to be owned by or linked to
        that execution, and keeps its restricted/quarantine raw policy.
        """
        from moonmind.workflows.temporal.artifacts import (
            TemporalArtifactRepository,
            TemporalArtifactService,
        )

        async with self._session_factory() as session:
            service = TemporalArtifactService(
                TemporalArtifactRepository(session),
                transaction_ownership=ArtifactTransactionOwnership.STANDALONE,
            )
            _artifact, payload = await service.read(
                artifact_id=artifact_id,
                access=ArtifactAccessContext.for_execution(
                    workflow_id, principal=self._principal
                ),
            )
        return payload

    async def read_codex_seed_checkpoint(self, artifact_ref: str, *, request):
        """Read the exact scoped checkpoint and its recorded plan, not arbitrary refs."""
        from moonmind.schemas.temporal_models import StepExecutionCheckpointModel
        identity, _binding, plan = await self._admitted_plan(
            request, noun="Codex seed checkpoint"
        )
        metadata = request.parameters.get("metadata") or {}
        hints = metadata.get("moonmind") or {}
        if (hints.get("sharedCheckpointRequired") is not True
            or hints.get("sharedStepCheckpointRef") != artifact_ref):
            raise OmnigentArtifactError("Codex seed checkpoint was not requested")
        body = await self._read_for_execution(
            self._artifact_id(artifact_ref), workflow_id=identity.workflow_id,
        )
        if len(body) > 4 * 1024 * 1024:
            raise OmnigentArtifactError("Codex seed checkpoint exceeds its bound")
        checkpoint = StepExecutionCheckpointModel.model_validate_json(body)
        source = checkpoint.source
        if (checkpoint.boundary not in {"after_execution", "after_gate", "before_publication"}
            or (source.workflow_id, source.run_id, source.logical_step_id)
            != (identity.workflow_id, identity.run_id, identity.logical_step_id)
            or source.execution_ordinal >= identity.execution_ordinal
            or self._artifact_id(checkpoint.task_input_snapshot_ref)
            != self._artifact_id(plan.payload.authority.taskInputSnapshotRef)
            or not checkpoint.plan_ref):
            raise OmnigentArtifactError("Codex seed checkpoint conflicts with its step")
        recorded = await self._read_for_execution(
            self._artifact_id(checkpoint.plan_ref), workflow_id=identity.workflow_id,
        )
        if len(recorded) > 4 * 1024 * 1024:
            raise OmnigentArtifactError("Codex seed checkpoint plan exceeds its bound")
        return body, recorded

    async def read_repository_access_snapshot(
        self, artifact_ref: str, *, request: AgentExecutionRequest
    ) -> bytes:
        """Delegate only a persisted plan's snapshot to its linked execution."""
        identity, _binding, plan = await self._admitted_plan(
            request, noun="repository snapshot"
        )
        artifact_id = self._artifact_id(artifact_ref)
        admitted_ids = {
            self._artifact_id(access["artifactRef"])
            for access in plan.payload.resolvedTools.get(
                "repositoryAccess", {}
            ).values()
        }
        if artifact_id not in admitted_ids:
            raise OmnigentArtifactError(
                "repository snapshot is not admitted by the execution plan"
            )
        return await self._read_for_execution(
            artifact_id, workflow_id=identity.workflow_id
        )

    async def read_admitted_input(
        self, artifact_ref: str, *, request: AgentExecutionRequest
    ) -> bytes:
        """Read one ref from the verified plan's admitted input closure.

        The closure is the plan's own inputs plus the content refs named by
        its admitted Skill manifest. Any other ref is denied before the store
        is consulted, so a forged or sibling ref never reaches delegation.
        """
        from moonmind.workflows.temporal.artifacts import (
            TemporalArtifactRepository,
            TemporalArtifactService,
        )

        identity, binding, plan = await self._admitted_plan(
            request, noun="admitted input"
        )
        artifact_id = self._artifact_id(artifact_ref)
        admitted_ids = _artifact_ids(
            _execution_plan_input_refs(plan, binding), strict=False
        )
        manifest_id = _skill_manifest_id(plan, strict=False)
        if artifact_id not in admitted_ids and manifest_id is not None:
            async with self._session_factory() as session:
                admitted_ids |= await _skill_content_ids(
                    TemporalArtifactService(
                        TemporalArtifactRepository(session),
                        transaction_ownership=ArtifactTransactionOwnership.STANDALONE,
                    ),
                    manifest_id,
                    workflow_id=identity.workflow_id,
                    access=ArtifactAccessContext.for_execution(
                        identity.workflow_id, principal=self._principal
                    ),
                )
        if artifact_id not in admitted_ids:
            raise OmnigentArtifactError(
                "artifact is not an admitted input of the execution plan"
            )
        return await self._read_for_execution(
            artifact_id, workflow_id=identity.workflow_id
        )

    async def read_selected_agent_source(
        self, artifact_ref: str, *, request: AgentExecutionRequest
    ) -> bytes:
        """Admit only the bundle the planner verified against its stored profile.

        Selection can belong to a schedule definition rather than the current
        occurrence. Link the selected source to this concrete execution, keeping
        its original owner and the artifact service's raw-content restrictions.
        """
        identity = request.step_execution
        if identity is None:
            raise OmnigentArtifactError(
                "Agent source read requires Step Execution authority"
            )
        from moonmind.workflows.temporal.artifacts import TemporalArtifactRepository

        artifact_id = self._artifact_id(artifact_ref)
        async with self._session_factory() as session:
            await _link_execution_input(
                TemporalArtifactRepository(session),
                artifact_id,
                workflow_id=identity.workflow_id,
                run_id=identity.run_id,
            )
            await session.commit()
        return await self._read_for_execution(
            artifact_id, workflow_id=identity.workflow_id
        )

    async def read_requested_skill_snapshot(
        self, artifact_ref: str, *, request: AgentExecutionRequest
    ) -> bytes:
        """Read the Skill manifest the workflow selected, before a plan exists.

        Only the request's own resolved Skill set ref is readable. The plan
        will admit that exact manifest, so it is linked to the Step Execution
        here, ahead of admission: a manifest linked to another execution or
        to none is otherwise unreadable to the planner. Without that identity
        the gateway's bare principal remains subject to the ownership policy.
        """
        identity = request.step_execution
        requested = {
            str(ref).strip()
            for ref in (
                request.resolved_skillset_ref,
                identity.resolved_skillset_ref if identity else None,
            )
            if ref
        }
        if str(artifact_ref).strip() not in requested:
            raise OmnigentArtifactError(
                "Skill snapshot is not the request's resolved Skill set"
            )
        if identity is None:
            return await self.read_bytes(artifact_ref)
        from moonmind.workflows.temporal.artifacts import TemporalArtifactRepository

        artifact_id = self._artifact_id(artifact_ref)
        async with self._session_factory() as session:
            await _link_execution_input(
                TemporalArtifactRepository(session),
                artifact_id,
                workflow_id=identity.workflow_id,
                run_id=identity.run_id,
            )
            await session.commit()
        return await self._read_for_execution(
            artifact_id, workflow_id=identity.workflow_id
        )

    async def read_chunks(
        self,
        *,
        artifact_id: str,
        access: ArtifactAccessContext,
        chunk_size: int,
    ) -> tuple[Any, Any]:
        """Expose the bounded artifact stream used by workspace projection."""

        from moonmind.workflows.temporal.artifacts import (
            TemporalArtifactRepository,
            TemporalArtifactService,
        )

        async with self._session_factory() as session:
            service = TemporalArtifactService(
                TemporalArtifactRepository(session),
                transaction_ownership=ArtifactTransactionOwnership.STANDALONE,
            )
            return await service.read_chunks(
                artifact_id=self._artifact_id(artifact_id),
                access=access,
                chunk_size=chunk_size,
            )

    async def get_metadata(
        self,
        *,
        artifact_id: str,
        access: ArtifactAccessContext,
    ) -> tuple[Any, ...]:
        """Expose artifact links so attachment authority is verified pre-launch."""

        from moonmind.workflows.temporal.artifacts import (
            TemporalArtifactRepository,
            TemporalArtifactService,
        )

        async with self._session_factory() as session:
            service = TemporalArtifactService(
                TemporalArtifactRepository(session),
                transaction_ownership=ArtifactTransactionOwnership.STANDALONE,
            )
            return await service.get_metadata(
                artifact_id=self._artifact_id(artifact_id),
                access=access,
            )


class LocalOmnigentArtifactGateway(OmnigentArtifactGateway):
    """Local MoonMind artifact gateway for Omnigent evidence capture."""

    def __init__(
        self,
        *,
        root: str | Path = "var/artifacts/omnigent",
        readable_refs: dict[str, str] | None = None,
    ) -> None:
        self._root = Path(root).resolve()
        self._readable_refs = dict(readable_refs or {})

    async def write_json(
        self,
        *,
        request: AgentExecutionRequest,
        name: str,
        payload: Any,
        link_type: str,
    ) -> str:
        data = json.dumps(payload, indent=2, sort_keys=True, default=str)
        return await self.write_text(
            request=request,
            name=name,
            payload=f"{data}\n",
            link_type=link_type,
            content_type="application/json",
        )

    async def write_text(
        self,
        *,
        request: AgentExecutionRequest,
        name: str,
        payload: str,
        link_type: str,
        content_type: str = "text/plain",
    ) -> str:
        return await self.write_bytes(
            request=request,
            name=name,
            payload=payload.encode("utf-8"),
            link_type=link_type,
            content_type=content_type,
        )

    async def write_bytes(
        self,
        *,
        request: AgentExecutionRequest,
        name: str,
        payload: bytes,
        link_type: str,
        content_type: str = "application/octet-stream",
    ) -> str:
        safe_correlation = _safe_artifact_segment(request.correlation_id)
        safe_name = _safe_artifact_name(name)
        # Re-admissions publish the same named evidence for different attempts.
        # A returned ref must keep its bytes and metadata after the next write.
        object_digest = hashlib.sha256(
            json.dumps([content_type, link_type]).encode("utf-8") + b"\0" + payload
        ).hexdigest()
        path = (self._root / safe_correlation / object_digest / safe_name).resolve()
        if not path.is_relative_to(self._root):
            raise OmnigentArtifactError("Omnigent artifact path escapes artifact root")
        digest = hashlib.sha256(payload).hexdigest()
        metadata_path = path.with_suffix(f"{path.suffix}.metadata.json")
        metadata_payload = (
            json.dumps(
                {
                    "contentType": content_type,
                    "linkType": link_type,
                    "sha256": digest,
                    "sizeBytes": len(payload),
                },
                indent=2,
                sort_keys=True,
            )
            + "\n"
        )
        # Surface filesystem persistence failures (disk full, permission,
        # missing directory) as OmnigentArtifactError so the §17 required
        # artifact-persistence handler classifies them instead of letting a
        # raw OSError escape the activity.
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=path.parent) as staging:
                staged = Path(staging) / "content"
                staged.write_bytes(payload)
                os.replace(staged, path)
                staged.write_text(metadata_payload, encoding="utf-8")
                os.replace(staged, metadata_path)
        except OSError as exc:
            raise OmnigentArtifactError(
                f"Unable to persist Omnigent artifact '{safe_name}': {exc}"
            ) from exc
        return f"artifact://omnigent/{safe_correlation}/{object_digest}/{safe_name}"

    async def read_text(self, artifact_ref: str) -> str:
        if artifact_ref in self._readable_refs:
            return self._readable_refs[artifact_ref]
        prefix = "artifact://omnigent/"
        if artifact_ref.startswith(prefix):
            relative = artifact_ref[len(prefix) :]
            # Normalize the attacker-influenced ref, then require the result to
            # stay under the artifact root before any read (path-traversal guard).
            base = os.path.realpath(self._root)
            fullpath = os.path.realpath(os.path.join(base, relative))
            if not fullpath.startswith(base):
                raise OmnigentArtifactError(
                    f"Omnigent artifact ref escapes artifact root: {artifact_ref}"
                )
            if fullpath != base and not fullpath.startswith(base + os.sep):
                raise OmnigentArtifactError(
                    f"Omnigent artifact ref escapes artifact root: {artifact_ref}"
                )
            if os.path.isfile(fullpath):
                with open(fullpath, encoding="utf-8") as handle:
                    return handle.read()
        raise OmnigentArtifactError(
            f"Unable to dereference artifact ref: {artifact_ref}"
        )

    async def read_bytes(self, artifact_ref: str) -> bytes:
        if artifact_ref in self._readable_refs:
            return self._readable_refs[artifact_ref].encode("utf-8")
        prefix = "artifact://omnigent/"
        if artifact_ref.startswith(prefix):
            relative = artifact_ref[len(prefix) :]
            # Normalize the attacker-influenced ref, then require the result to
            # stay under the artifact root before any read (path-traversal guard).
            base = os.path.realpath(self._root)
            fullpath = os.path.realpath(os.path.join(base, relative))
            if not fullpath.startswith(base):
                raise OmnigentArtifactError(
                    f"Omnigent artifact ref escapes artifact root: {artifact_ref}"
                )
            if fullpath != base and not fullpath.startswith(base + os.sep):
                raise OmnigentArtifactError(
                    f"Omnigent artifact ref escapes artifact root: {artifact_ref}"
                )
            if os.path.isfile(fullpath):
                with open(fullpath, "rb") as handle:
                    return handle.read()
        raise OmnigentArtifactError(
            f"Unable to dereference artifact ref: {artifact_ref}"
        )


def _safe_artifact_segment(value: object) -> str:
    text = re.sub(r"[^A-Za-z0-9_.-]+", "-", str(value or "").strip()).strip("-")
    if text in {".", ".."}:
        return "segment"
    return text[:120] or "run"


def _safe_artifact_name(value: object) -> str:
    text = str(value or "").replace("\\", "/").strip().strip("/")
    parts = [_safe_artifact_segment(part) for part in text.split("/") if part.strip()]
    return "/".join(parts) or "artifact"


async def _capture_artifact_json(
    gateway: OmnigentArtifactGateway,
    request: AgentExecutionRequest,
    refs: dict[str, str],
    *,
    key: str,
    name: str,
    payload: Any,
    link_type: str,
) -> str:
    # Artifact payloads are durable evidence. Apply the common structured
    # redactor at the gateway boundary as defense in depth for diagnostics and
    # other capture paths that should never receive host credential material.
    safe_payload = redact_sensitive_payload(payload)
    ref = await gateway.write_json(
        request=request,
        name=name,
        payload=safe_payload,
        link_type=link_type,
    )
    refs[key] = ref
    return ref


def _compact_summary(value: object | None, *, fallback: str) -> str:
    text = str(value or fallback).strip() or fallback
    return text[:4096]


# Diff/patch capture is capability-probed and never fatal on its own (§12.3), so
# `workspaceDiffs` is intentionally excluded here.
_HARVESTED_FILE_KINDS = ("changedFiles", "workspaceFiles", "sessionFiles")


def _optional_resource_harvest_failed(manifest: dict[str, Any]) -> bool:
    """True when an optional resource-harvest step did not save every listed file.

    Diff/patch capability probes are excluded because §12.3 keeps them
    non-fatal; only changed-file, workspace-file, and session-file harvest
    failures count toward the §17 optional-resource-harvest outcome.
    """

    if any(
        manifest.get(f"{kind}{state}")
        for kind in _HARVESTED_FILE_KINDS
        for state in ("Unavailable", "Incomplete")
    ):
        return True
    return any(
        isinstance(item, dict) and item.get("unavailable")
        for kind in _HARVESTED_FILE_KINDS
        for item in (manifest.get(kind) or [])
    )


_CLAUDE_QUOTA_RESET = re.compile(
    r"you've hit your (?:5-hour |weekly |session |usage )?limit\s*·\s*resets\s+"
    r"(1[0-2]|[1-9])(?::([0-5][0-9]))?(am|pm)\s+\(UTC\)",
    re.IGNORECASE,
)


def _native_quota_reset_at(message: Any, snapshot: Mapping[str, Any]) -> str | None:
    """Resolve Claude's UTC clock against the original observation on recovery."""
    if not isinstance(message, str):
        return None
    match = _CLAUDE_QUOTA_RESET.fullmatch(message.strip())
    if match is None:
        return None
    observed_at = snapshot.get("providerFailureObservedAt")
    if not observed_at:
        # Omnigent writes the message and timestamp together. Session updated_at
        # also advances on metadata edits long after a terminal failure.
        labels = snapshot.get("labels")
        if (
            not isinstance(labels, Mapping)
            or labels.get("omnigent.last_task_error_message") != message
        ):
            return None
        observed_at = labels.get("omnigent.last_task_error_at")
    if not isinstance(observed_at, str):
        return None
    try:
        if observed_at.isdecimal():  # Omnigent stores epoch seconds in its labels.
            observed = datetime.fromtimestamp(int(observed_at), tz=UTC)
        else:
            observed = datetime.fromisoformat(observed_at)
            if observed.tzinfo is None:
                return None
            observed = observed.astimezone(UTC)
        hour = int(match[1]) % 12 + (12 if match[3].lower() == "pm" else 0)
        observed_minute = observed.replace(second=0, microsecond=0)
        reset = observed_minute.replace(hour=hour, minute=int(match[2] or 0))
        if reset < observed_minute:
            reset += timedelta(days=1)
    except (OverflowError, OSError, ValueError):
        return None
    return reset.isoformat()


def _snapshot_provider_failure(
    snapshot: Mapping[str, Any],
) -> ProviderFailureEvent | None:
    """Normalize the owned terminal error, preserving structured provider facts."""
    source = snapshot.get("providerFailure")
    event = provider_failure_event_from_metadata(source)
    if event is None:
        task_error = snapshot.get("last_task_error")
        if not isinstance(task_error, Mapping):
            return None
        source = dict(task_error)
        if "providerErrorCode" not in source and "provider_error_code" not in source:
            source["providerErrorCode"] = source.get("code")
        event = provider_failure_event_from_metadata(source)
        if event is None or (
            event.provider_error_class is None
            and event.retry_recommendation is None
            and event.observation == "confirmed"
            and event.retry_disposition == "unknown"
        ):
            classification = classify_provider_failure(source.get("message"))
            if classification is not None:
                source["providerErrorClass"] = classification.provider_error_class
                event = provider_failure_event_from_metadata(source)
        if (
            event is not None
            and event.provider_error_class == "rate_limit"
            and not event.reset_at
            and event.retry_after_seconds is None
        ):
            reset_at = _native_quota_reset_at(source.get("message"), snapshot)
            if reset_at is not None:
                event = replace(event, reset_at=reset_at)
    if (
        event is not None
        and event.retry_disposition == "unknown"
        and event.observation == "confirmed"
        and "retryDisposition" not in source
        and "retry_disposition" not in source
    ):
        # A classifier default is not an explicit provider retry policy. Keep
        # the result's ordinary failure-class fallback through durable recovery.
        event = replace(event, retry_disposition=None)
    return event


def observed_model_selection(
    request: AgentExecutionRequest, snapshot: Mapping[str, Any] | None
) -> dict[str, Any] | None:
    """Compare the admitted session model with what the session reports.

    Omnigent clears a session model it cannot serve and launches on the
    provider default. Keep the requested, current and reported models apart
    so a replaced selection is disclosed, never labelled as the requested one.
    """

    def clean(value: object) -> str | None:
        return str(value).strip() or None if value is not None else None

    parameters = request.parameters if isinstance(request.parameters, dict) else {}
    omnigent = parameters.get("omnigent")
    session = omnigent.get("session") if isinstance(omnigent, Mapping) else None
    requested = (
        clean(session.get("modelOverride")) if isinstance(session, Mapping) else None
    )
    if requested is None or not isinstance(snapshot, Mapping):
        return None
    if "model_override" not in snapshot and "llm_model" not in snapshot:
        return None
    current = clean(snapshot.get("model_override"))
    unqualified = {requested, requested.split("/", 1)[-1]}
    return {
        "requestedModel": requested,
        "sessionModelOverride": current,
        # The harness-reported model when it reported one, else the agent's.
        "reportedModel": clean(snapshot.get("llm_model")),
        "status": (
            "matched"
            if current is not None and current.split("/", 1)[-1] in unqualified
            else "replaced"
        ),
    }


def build_omnigent_result(
    *,
    request: AgentExecutionRequest,
    terminal_status: str,
    session_id: str,
    agent_id: str | None,
    final_snapshot: dict[str, Any],
    event_count: int,
    capture_bundle: OmnigentCaptureBundle,
    failure_summary: str | None = None,
    provider_error_code: str | None = None,
    failure_reason: OmnigentFailureReason | None = None,
    require_full_evidence: bool = False,
) -> AgentRunResult:
    """Build compact terminal canonical result for Omnigent.

    ``failure_reason`` selects an explicit §17 classifier row (for example a
    first-message digest mismatch that must map to ``user_error`` even though
    the terminal status is ``failed``). When omitted, the failure class is
    derived from the terminal status via the same §17 classifier.
    """

    output_refs = list(capture_bundle.output_refs)
    diagnostics_ref = capture_bundle.diagnostics_ref
    if not output_refs:
        raise OmnigentContractError(
            "Omnigent result requires MoonMind output artifact refs"
        )
    if not diagnostics_ref:
        raise OmnigentContractError(
            "Omnigent result requires a MoonMind diagnostics artifact ref"
        )
    _assert_no_provider_native_refs(
        [*output_refs, diagnostics_ref, *capture_bundle.metadata_refs.values()]
    )
    failure_class = (
        classify_omnigent_failure(
            failure_reason,
            require_full_evidence=require_full_evidence,
        )
        if failure_reason is not None
        else failure_class_for_terminal_status(terminal_status)
    )
    retry_recommendation = None
    provider_failure = final_snapshot.get("providerFailure")
    task_error = final_snapshot.get("last_task_error")
    if terminal_status == "failed" and isinstance(task_error, dict):
        failure_summary = failure_summary or task_error.get("message")
        provider_error_code = provider_error_code or task_error.get("code")
    if terminal_status == "failed":
        provider_error_code = provider_error_code or final_snapshot.get(
            "providerErrorCode"
        )
        # Omnigent's native status wire contract uses this code for all native
        # harnesses, including OpenCode. Interpret it at the provider boundary;
        # the workflow consumes the canonical retry recommendation.
        if provider_error_code == "codex_reauth_required":
            failure_class = classify_omnigent_failure(
                OmnigentFailureReason.AUTH_FAILURE
            )
            retry_recommendation = "reauthenticate"
        if failure_reason is None:
            event = _snapshot_provider_failure(final_snapshot)
            if event is not None:
                provider_failure = event.to_metadata()
                provider_error_code = provider_error_code or event.provider_error_code
                retry_recommendation = (
                    retry_recommendation or event.retry_recommendation
                )
                if event.provider_error_class in {
                    "auth",
                    "credential_scope",
                    "rate_limit",
                    "capacity",
                }:
                    failure_class = "integration_error"

    # A classified failure must never be summarized with the provider's
    # success snapshot text (for example a full-evidence harvest escalation on
    # a "completed" session whose snapshot summary still says "done"). Prefer an
    # explicit failure summary so operators are not told a failed run succeeded.
    if failure_class is not None and failure_summary:
        summary = failure_summary
    else:
        summary = final_snapshot.get("summary") or failure_summary
    if not summary:
        summary = (
            "Omnigent session completed"
            if terminal_status == "completed"
            else "Omnigent session failed"
        )

    metadata = {
        "providerName": "omnigent",
        "normalizedStatus": terminal_status,
        "omnigentSessionId": session_id,
        "idempotencyKey": request.idempotency_key,
        "sseEventsCaptured": event_count,
        "correlationId": request.correlation_id,
    }
    if agent_id:
        metadata["omnigentAgentId"] = agent_id
    if capture_bundle.capture_manifest_ref:
        metadata["captureManifestRef"] = capture_bundle.capture_manifest_ref
    if capture_bundle.external_state_ref:
        metadata["externalStateRef"] = capture_bundle.external_state_ref
        metadata["stateCheckpointRef"] = capture_bundle.external_state_ref
        metadata["checkpointKind"] = "external_state_ref"
    model_selection = observed_model_selection(request, final_snapshot)
    if model_selection is not None:
        metadata["modelSelection"] = model_selection
    parameters = request.parameters if isinstance(request.parameters, dict) else {}
    request_metadata = parameters.get("metadata")
    moonmind_metadata = (
        request_metadata.get("moonmind") if isinstance(request_metadata, dict) else None
    )
    initial_context_pack_ref = (
        str(moonmind_metadata.get("latestContextPackRef") or "").strip()
        if isinstance(moonmind_metadata, dict)
        else ""
    )
    if initial_context_pack_ref:
        metadata["initialContextPackRef"] = initial_context_pack_ref
    report_output = parameters.get("reportOutput")
    if isinstance(report_output, Mapping) and report_output.get("enabled") is True:
        # Native snapshots carry the answer in ordered conversation items, not
        # `summary`. Project only this turn's bounded answer into the existing
        # report input; the full snapshot remains a durable artifact.
        items = final_snapshot.get("items")
        for item in reversed(items if isinstance(items, list) else []):
            if not isinstance(item, Mapping) or item.get("type") != "message":
                continue
            data = item.get("data")
            if not isinstance(data, Mapping):
                continue
            if data.get("role") == "user":
                break
            if data.get("role") != "assistant":
                continue
            content = data.get("content")
            if not isinstance(content, list):
                continue
            answer = redact_sensitive_text(
                "".join(
                    block["text"]
                    for block in content
                    if isinstance(block, Mapping) and isinstance(block.get("text"), str)
                )
            ).strip()
            if answer:
                encoded = answer.encode("utf-8")
                metadata["lastAssistantText"] = encoded[:4096].decode(
                    "utf-8", errors="ignore"
                )
                if len(encoded) > 4096:
                    metadata["lastAssistantTextTruncated"] = True
                break
    metadata.update(capture_bundle.metadata_refs)
    snapshot_metadata_keys = {
        "omnigentAgentName": "omnigent_agent_name",
        "hostType": "host_type",
        "workspace": "workspace",
        "githubPrUrl": "github_pr_url",
    }
    for metadata_key, snake_key in snapshot_metadata_keys.items():
        value = final_snapshot.get(metadata_key) or final_snapshot.get(snake_key)
        if value:
            metadata[metadata_key] = str(value)

    return AgentRunResult(
        executionState=(
            terminal_status
            if terminal_status
            in {"completed", "failed", "canceled", "timed_out", "delivery_unknown"}
            else "unknown"
        ),
        objectiveOutcome=final_snapshot.get("objectiveOutcome")
        or (
            "succeeded"
            if terminal_status == "completed" and failure_class is None
            else (
                "failed"
                if terminal_status in {"completed", "failed", "timed_out"}
                else "cancelled"
                if terminal_status == "canceled"
                else "unknown"
            )
        ),
        publicationState=final_snapshot.get("publicationState", "unknown"),
        providerFailure=provider_failure,
        observation=(
            "unavailable"
            if terminal_status in {"delivery_unknown", "unknown"}
            else "confirmed"
        ),
        secondaryErrors=[
            *(final_snapshot.get("secondaryErrors") or []),
            *(
                [
                    {
                        "code": "optional_resource_harvest_failed",
                        "diagnosticsRef": str(diagnostics_ref),
                    }
                ]
                if capture_bundle.optional_harvest_failed
                else []
            ),
        ],
        outputRefs=output_refs,
        summary=_compact_summary(
            summary,
            fallback="Omnigent session reached a terminal status",
        ),
        diagnosticsRef=str(diagnostics_ref),
        failureClass=failure_class,
        providerErrorCode=provider_error_code,
        retryRecommendation=retry_recommendation,
        metadata=metadata,
    )


def build_omnigent_terminal_refs(
    capture_bundle: OmnigentCaptureBundle,
    *,
    terminal_status: str,
    final_snapshot: dict[str, Any],
) -> dict[str, Any]:
    """Build bridge-store terminal refs from published MoonMind artifacts."""

    output_refs = list(capture_bundle.output_refs)
    diagnostics_ref = capture_bundle.diagnostics_ref
    metadata_refs = dict(capture_bundle.metadata_refs)
    _assert_no_provider_native_refs(
        [*output_refs, diagnostics_ref, *metadata_refs.values()]
    )
    summary = _compact_summary(
        final_snapshot.get("summary"),
        fallback=(
            "Omnigent session completed"
            if terminal_status == "completed"
            else "Omnigent session failed"
        ),
    )
    required_evidence_failed = (
        terminal_status == "completed"
        and capture_bundle.resource_harvest_failure_class is not None
    )
    terminal_refs = {
        "outputRefs": output_refs,
        "diagnosticsRef": diagnostics_ref,
        "metadataRefs": metadata_refs,
        "resourceProjection": dict(capture_bundle.resource_projection),
        "failureClass": (
            capture_bundle.resource_harvest_failure_class
            if required_evidence_failed
            else failure_class_for_terminal_status(terminal_status)
        ),
        "failureCode": (
            "omnigent_required_resource_evidence_missing"
            if required_evidence_failed
            else final_snapshot.get("providerErrorCode")
            or final_snapshot.get("failureCode")
        ),
        "summary": (
            "Required Omnigent resource evidence was missing after session completion"
            if required_evidence_failed
            else summary
        ),
    }
    if terminal_status == "failed":
        event = _snapshot_provider_failure(final_snapshot)
        if event is not None:
            terminal_refs["providerFailure"] = event.to_metadata()
    return terminal_refs


def _assert_no_provider_native_refs(refs: list[str]) -> None:
    bad = [ref for ref in refs if str(ref).startswith("omnigent://")]
    if bad:
        raise OmnigentContractError(
            "Omnigent terminal result cannot expose provider-native refs"
        )


async def _capture_read(
    read: Callable[..., Awaitable[Any]], *args: Any, deadline: float
) -> Any:
    """Spend one shared remote-read budget without timing out artifact writes."""

    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Omnigent resource harvest deadline exceeded")
    try:
        return await asyncio.wait_for(read(*args), timeout=remaining)
    except TimeoutError as exc:
        raise TimeoutError("Omnigent resource harvest deadline exceeded") from exc


@dataclass
class _HarvestBudget:
    """The time and bytes that a series of remote reads shares."""

    deadline: float
    total_bytes: int
    spent_bytes: int = 0

    def for_listing(self) -> _HarvestBudget:
        """Allow a listing its own bytes, all pages together.

        Contents that use up the harvest's total then still leave later groups
        their listing, which names the files that are left out.
        """

        return _HarvestBudget(self.deadline, _MAX_OMNIGENT_CONTENT_BYTES)

    def _spend(self, received: int) -> None:
        """Count bytes as they arrive, and stop the read that exceeds the total.

        One read can receive more than its content limit: a broken one starts
        over, and a JSON preview is larger than its content.
        """

        self.spent_bytes += received
        if received and self.spent_bytes > self.total_bytes:
            raise OmnigentResourceTooLargeError(self.total_bytes)

    async def read(
        self,
        read: Callable[..., Awaitable[Any]],
        *args: Any,
        listed_bytes: int | None = None,
    ) -> Any:
        """Read one resource, or raise the limit that leaves it out.

        A listed size can only rule a download out. The bytes that arrive are
        still counted, because the size may be missing or out of date.
        """

        remaining = max(0, self.total_bytes - self.spent_bytes)
        limit = min(_MAX_OMNIGENT_CONTENT_BYTES, remaining)
        over_total = (
            f"needs more than the {remaining} bytes left of the "
            f"{self.total_bytes}-byte total harvest limit"
        )
        too_large = (
            f"content exceeds the {_MAX_OMNIGENT_CONTENT_BYTES}-byte harvest limit"
            if limit == _MAX_OMNIGENT_CONTENT_BYTES
            or (listed_bytes or 0) > _MAX_OMNIGENT_CONTENT_BYTES
            else over_total
        )
        if listed_bytes is not None and listed_bytes > limit:
            raise _HarvestLimitExceeded(
                f"{too_large} (listed as {listed_bytes} bytes, not downloaded)"
            )
        try:
            return await _capture_read(
                partial(read, max_bytes=limit, on_read=self._spend),
                *args,
                deadline=self.deadline,
            )
        except OmnigentResourceTooLargeError as exc:
            if remaining > limit and self.spent_bytes > self.total_bytes:
                too_large = over_total
            raise _HarvestLimitExceeded(f"{too_large} (download stopped)") from exc


@dataclass(frozen=True)
class _SavedFile:
    """A downloaded workspace file, and the version its listing named."""

    version: tuple[int, int]
    artifact_ref: str
    digest: str


# Omnigent leaves a session "idle" after each turn; the others end it.
_SETTLED_SESSION_STATUSES = frozenset(
    {"idle", "completed", "failed", "canceled", "cancelled", "stopped", "timed_out"}
)


def _session_has_settled(
    session_id: str, terminal_status: str, snapshot: Mapping[str, Any]
) -> bool:
    """Whether nothing is left running that could still write to the workspace.

    The run's outcome alone does not tell: MoonMind can give up on a session
    that still works. Only a snapshot with an ID came from the server.
    """

    return (
        terminal_status in _SETTLED_SESSION_STATUSES - {"idle"}
        and snapshot.get("id") == session_id
        and snapshot.get("status") in _SETTLED_SESSION_STATUSES
        and not snapshot.get("background_task_count")
    )


def _listed_number(item: Mapping[str, Any], key: str) -> int | None:
    value = item.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _listed_bytes(item: Mapping[str, Any]) -> int | None:
    """Return the size Omnigent lists for a workspace or session file."""

    metadata = item.get("metadata")
    return _listed_number(metadata if isinstance(metadata, Mapping) else item, "bytes")


def _listed_version(item: Mapping[str, Any]) -> tuple[int, int] | None:
    size, modified_at = _listed_bytes(item), _listed_number(item, "modified_at")
    return None if size is None or modified_at is None else (size, modified_at)


async def _reread_saved_file(
    artifact_gateway: OmnigentArtifactGateway,
    saved: _SavedFile | None,
    item: Mapping[str, Any],
) -> bytes | None:
    """Return a file saved earlier in this harvest if ``item`` is the same version.

    The changed listing precedes the download and the workspace listing follows
    it, so a version named by both is the one that was downloaded. Reading it
    back from its artifact means that no contents are kept in memory meanwhile.
    """

    if saved is None or saved.version != _listed_version(item):
        return None
    try:
        content = await artifact_gateway.read_bytes(saved.artifact_ref)
    except Exception as exc:
        _LOGGER.warning(
            "Saved Omnigent file %s could not be read back, downloading it again: %s",
            saved.artifact_ref,
            redact_sensitive_text(_compact_summary(exc, fallback="read failed")),
        )
        return None
    return content if hashlib.sha256(content).hexdigest() == saved.digest else None


async def _harvest_changed_files(
    *,
    client: OmnigentHttpClient,
    artifact_gateway: OmnigentArtifactGateway,
    request: AgentExecutionRequest,
    session_id: str,
    manifest: dict[str, Any],
    refs: dict[str, str],
    budget: _HarvestBudget,
    saved_files: dict[str, _SavedFile],
) -> list[dict[str, Any]]:
    """Save the changed files, and note in ``saved_files`` which can be reused."""

    try:
        changed = await budget.for_listing().read(client.list_changed_files, session_id)
    except Exception as exc:
        manifest["changedFilesUnavailable"] = _compact_summary(
            exc,
            fallback="changed files unavailable",
        )
        return []
    index_ref = await _capture_artifact_json(
        artifact_gateway,
        request,
        refs,
        key="changedFilesIndexRef",
        name="output.omnigent.changed_files.index.json",
        payload=changed,
        link_type="output.omnigent.changed_files.index",
    )
    manifest["changedFilesIndexRef"] = index_ref
    file_items = _resource_items(changed)[:_MAX_OMNIGENT_HARVEST_ITEMS]
    harvested: list[dict[str, Any]] = []
    for item in file_items:
        path = str(
            item.get("path")
            or item.get("file_path")
            or item.get("filePath")
            or item.get("name")
            or ""
        ).strip()
        if not path:
            continue
        try:
            content = await budget.read(
                client.get_workspace_file,
                session_id,
                path,
                listed_bytes=_listed_bytes(item),
            )
        except Exception as exc:
            entry = {
                "path": path,
                "unavailable": _compact_summary(
                    exc,
                    fallback="changed file content unavailable",
                ),
            }
            deleted = str(item.get("status") or "").strip().lower() == "deleted"
            if deleted and not isinstance(exc, _HarvestLimitExceeded):
                # The turn removed this file, so there is no content to save.
                entry["changeStatus"] = "deleted"
            harvested.append(entry)
            continue
        ref = await artifact_gateway.write_bytes(
            request=request,
            name=f"output.omnigent.changed_files/{path}",
            payload=content,
            link_type="output.omnigent.changed_file",
        )
        harvested.append(_harvested_resource(path, ref, content))
        version = _listed_version(item)
        if version is not None and version[0] == len(content):
            digest = hashlib.sha256(content).hexdigest()
            saved_files[path] = _SavedFile(version, ref, digest)
    manifest["changedFiles"] = harvested
    _note_incomplete_listing(
        manifest, "changedFiles", _unpaged_listing_gap(changed, harvested)
    )
    manifest.setdefault("patchUnavailable", True)
    return file_items


async def _harvest_workspace_files(
    *,
    client: OmnigentHttpClient,
    artifact_gateway: OmnigentArtifactGateway,
    request: AgentExecutionRequest,
    session_id: str,
    manifest: dict[str, Any],
    refs: dict[str, str],
    budget: _HarvestBudget,
    saved_files: Mapping[str, _SavedFile],
) -> None:
    try:
        listing = await _read_listing(
            client.list_workspace_files,
            session_id,
            identify=_resource_path,
            budget=budget.for_listing(),
        )
    except Exception as exc:
        manifest["workspaceFilesUnavailable"] = _compact_summary(
            exc,
            fallback="workspace files unavailable",
        )
        return
    index_ref = await _capture_artifact_json(
        artifact_gateway,
        request,
        refs,
        key="workspaceFilesIndexRef",
        name="output.omnigent.workspace_files.index.json",
        payload=listing.index,
        link_type="output.omnigent.workspace_files.index",
    )
    manifest["workspaceFilesIndexRef"] = index_ref
    harvested: list[dict[str, Any]] = []
    for path, item in listing.entries.items():
        if str(item.get("type") or item.get("kind") or "").strip().lower() in {
            "dir",
            "directory",
            "folder",
        }:
            harvested.append({"path": path, "skipped": "directory"})
            continue
        content = await _reread_saved_file(
            artifact_gateway, saved_files.get(path), item
        )
        reused = content is not None
        if content is None:
            try:
                content = await budget.read(
                    client.get_workspace_file,
                    session_id,
                    path,
                    listed_bytes=_listed_bytes(item),
                )
            except Exception as exc:
                harvested.append(
                    {
                        "path": path,
                        "unavailable": _compact_summary(
                            exc,
                            fallback="workspace file content unavailable",
                        ),
                    }
                )
                continue
        ref = await artifact_gateway.write_bytes(
            request=request,
            name=f"output.omnigent.workspace_files/{path}",
            payload=content,
            link_type="output.omnigent.workspace_file",
        )
        harvested.append(_harvested_resource(path, ref, content))
        if reused:
            harvested[-1]["reusedFrom"] = "changedFiles"
    manifest["workspaceFiles"] = harvested
    _note_incomplete_listing(
        manifest, "workspaceFiles", listing.incomplete, error=listing.error
    )


async def _harvest_workspace_diffs(
    *,
    client: OmnigentHttpClient,
    artifact_gateway: OmnigentArtifactGateway,
    request: AgentExecutionRequest,
    session_id: str,
    changed_items: list[dict[str, Any]],
    manifest: dict[str, Any],
    refs: dict[str, str],
    budget: _HarvestBudget,
) -> None:
    paths = [path for path in (_resource_path(item) for item in changed_items) if path][
        :_MAX_OMNIGENT_HARVEST_ITEMS
    ]
    if not paths:
        manifest["workspaceDiffs"] = []
        manifest["patchUnavailable"] = True
        return
    harvested: list[dict[str, Any]] = []
    for path in paths:
        try:
            diff = await budget.read(client.get_workspace_diff, session_id, path)
        except _HarvestLimitExceeded as exc:
            harvested.append({"path": path, "unavailable": str(exc)})
            continue
        except Exception as exc:
            manifest["workspaceDiffs"] = harvested
            manifest["workspaceDiffsUnavailable"] = _compact_summary(
                exc,
                fallback="workspace diff capability unavailable",
            )
            manifest["patchUnavailable"] = not any(
                item.get("artifactRef") for item in harvested
            )
            if not _patch_is_unsupported(exc):
                manifest.setdefault("incompleteListings", {})[
                    "workspaceDiffs"
                ] = "read_failed"
            return
        ref = await artifact_gateway.write_bytes(
            request=request,
            name=f"output.omnigent.workspace_diffs/{path}.diff",
            payload=diff,
            link_type="output.omnigent.workspace_diff",
            content_type="text/x-diff",
        )
        harvested.append(
            _harvested_resource(path, ref, diff, content_type="text/x-diff")
        )
    manifest["workspaceDiffs"] = harvested
    manifest["patchUnavailable"] = not any(item.get("artifactRef") for item in harvested)


async def _harvest_session_files(
    *,
    client: OmnigentHttpClient,
    artifact_gateway: OmnigentArtifactGateway,
    request: AgentExecutionRequest,
    session_id: str,
    manifest: dict[str, Any],
    refs: dict[str, str],
    budget: _HarvestBudget,
) -> None:
    try:
        listing = await _read_listing(
            client.list_session_files,
            session_id,
            identify=_session_file_id,
            budget=budget.for_listing(),
        )
    except Exception as exc:
        manifest["sessionFilesUnavailable"] = _compact_summary(
            exc,
            fallback="session files unavailable",
        )
        return
    index_ref = await _capture_artifact_json(
        artifact_gateway,
        request,
        refs,
        key="sessionFilesIndexRef",
        name="output.omnigent.session_files.index.json",
        payload=listing.index,
        link_type="output.omnigent.session_files.index",
    )
    manifest["sessionFilesIndexRef"] = index_ref
    harvested: list[dict[str, Any]] = []
    for file_id, item in listing.entries.items():
        filename = str(item.get("filename") or item.get("name") or file_id).strip()
        try:
            content = await budget.read(
                client.get_session_file_content,
                session_id,
                file_id,
                listed_bytes=_listed_bytes(item),
            )
        except Exception as exc:
            harvested.append(
                {
                    "fileId": file_id,
                    "filename": filename,
                    "unavailable": _compact_summary(
                        exc,
                        fallback="session file content unavailable",
                    ),
                }
            )
            continue
        ref = await artifact_gateway.write_bytes(
            request=request,
            name=f"output.omnigent.session_files/{file_id}/{filename}",
            payload=content,
            link_type="output.omnigent.session_file",
        )
        metadata_ref = await _capture_artifact_json(
            artifact_gateway,
            request,
            refs,
            key=f"sessionFileMetadataRef:{file_id}",
            name=f"output.omnigent.session_files/{file_id}/metadata.json",
            payload=item,
            link_type="output.omnigent.session_file.metadata",
        )
        harvested.append(
            {
                "fileId": file_id,
                "filename": filename,
                "artifactRef": ref,
                "metadataRef": metadata_ref,
                "contentType": _resource_content_type(filename),
                "sizeBytes": len(content),
            }
        )
    manifest["sessionFiles"] = harvested
    _note_incomplete_listing(
        manifest, "sessionFiles", listing.incomplete, error=listing.error
    )


def _resource_content_type(path: str) -> str:
    return mimetypes.guess_type(path)[0] or "application/octet-stream"


def _harvested_resource(
    path: str,
    artifact_ref: str,
    content: bytes,
    *,
    content_type: str | None = None,
) -> dict[str, Any]:
    return {
        "path": path,
        "artifactRef": artifact_ref,
        "contentType": content_type or _resource_content_type(path),
        "sizeBytes": len(content),
    }


def _resource_items(payload: dict[str, Any]) -> list[dict[str, Any]]:
    for key in ("items", "files", "changes", "data"):
        value = payload.get(key)
        if isinstance(value, list):
            return [item for item in value if isinstance(item, dict)]
        if isinstance(value, dict):
            nested = _resource_items(value)
            if nested:
                return nested
    return []


def _listing_entries(payload: Any) -> tuple[list[Any] | None, bool]:
    """Return a listing's raw entries and whether the server held more back."""

    more = False
    while isinstance(payload, Mapping):
        more = more or bool(payload.get("has_more") or payload.get("hasMore"))
        payload = next(
            (
                payload[key]
                for key in ("items", "files", "changes", "data")
                if isinstance(payload.get(key), (list, Mapping))
            ),
            None,
        )
    return payload, more


@dataclass(frozen=True)
class _Listing:
    """What reading one paged listing returned, and why it may lack entries."""

    entries: dict[str, dict[str, Any]]
    pages: list[dict[str, Any]]
    incomplete: str | None
    error: str | None

    @property
    def index(self) -> dict[str, Any]:
        """Keep each response as the server sent it, so none looks like the whole."""

        return {
            "pages": self.pages,
            "incomplete": self.incomplete,
            "error": self.error,
        }


async def _read_listing(
    read: Callable[..., Awaitable[Any]],
    session_id: str,
    *,
    identify: Callable[[dict[str, Any]], str],
    budget: _HarvestBudget,
) -> _Listing:
    """Read a listing page by page until it ends, fills the cap or runs out of time.

    Only ``has_more`` tells whether a page is the last: Omnigent ends a page
    early when its entries are long. It answers a cursor it does not know with
    the first page, so a page without new entries means that the cursor failed.
    A failed first page raises; a later one keeps the pages before it.
    """

    entries: dict[str, dict[str, Any]] = {}
    pages: list[dict[str, Any]] = []
    after: str | None = None
    incomplete: str | None = None
    error: str | None = None
    unidentified = False
    while True:
        try:
            page = await budget.read(
                partial(read, limit=_MAX_OMNIGENT_HARVEST_ITEMS, after=after),
                session_id,
            )
        except Exception as exc:
            if not pages:
                raise
            incomplete = (
                "listing_deadline_exceeded"
                if isinstance(exc, TimeoutError)
                else "listing_read_failed"
            )
            error = _compact_summary(exc, fallback="listing page unavailable")
            break
        pages.append({"after": after, "response": page})
        found, more = _listing_entries(page)
        if found is None:
            incomplete = "unrecognized_listing"
            break
        known = len(entries)
        for entry in found:
            identity = identify(entry) if isinstance(entry, dict) else ""
            if identity:
                entries.setdefault(identity, entry)
            else:
                unidentified = True
        if len(entries) > _MAX_OMNIGENT_HARVEST_ITEMS or (
            more and len(entries) == _MAX_OMNIGENT_HARVEST_ITEMS
        ):
            incomplete = "listing_truncated"
            break
        if not more:
            if unidentified:
                incomplete = "unidentified_entry"
            break
        after = str(page.get("last_id") or "")
        if not after or len(entries) == known:
            incomplete = "listing_cursor_invalid"
            break
    return _Listing(
        entries=dict(list(entries.items())[:_MAX_OMNIGENT_HARVEST_ITEMS]),
        pages=pages,
        incomplete=incomplete,
        error=error,
    )


def _unpaged_listing_gap(payload: Any, harvested: list[dict[str, Any]]) -> str | None:
    """Say why ``harvested`` does not account for every entry of one response."""

    entries, more = _listing_entries(payload)
    if entries is None:
        return "unrecognized_listing"
    if more or len(entries) > _MAX_OMNIGENT_HARVEST_ITEMS:
        return "listing_truncated"
    return "unidentified_entry" if len(harvested) < len(entries) else None


_INCOMPLETE_LISTING_MESSAGES = {
    "listing_truncated": (
        f"At most {_MAX_OMNIGENT_HARVEST_ITEMS} listed entries are saved, "
        "and this listing has more."
    ),
    "listing_deadline_exceeded": "Time ran out before the whole listing was read.",
    "listing_read_failed": "A later page of the listing could not be read.",
    "listing_cursor_invalid": (
        "Omnigent said the listing continues but did not return the next entries."
    ),
    "unrecognized_listing": "Omnigent did not answer with a listing.",
    "unidentified_entry": "Some listed entries have no path or ID to save them by.",
}


def _note_incomplete_listing(
    manifest: dict[str, Any],
    kind: str,
    reason: str | None,
    *,
    error: str | None = None,
) -> None:
    """Record that a listing has entries this capture did not see or save."""

    if reason is None:
        return
    manifest.setdefault("incompleteListings", {})[kind] = reason
    message = _INCOMPLETE_LISTING_MESSAGES[reason]
    manifest[f"{kind}Incomplete"] = f"{message} {error}" if error else message


def _patch_is_unsupported(exc: Exception) -> bool:
    """Whether the server has no patch to give, as opposed to failing to give it."""

    return isinstance(exc, OmnigentPatchUnsupportedError) or getattr(
        exc, "status_code", None
    ) in {404, 405, 501}


async def _read_full_transcript(
    client: OmnigentHttpClient,
    session_id: str,
    snapshot: dict[str, Any],
    *,
    deadline: float,
) -> dict[str, Any]:
    """Extend a snapshot to the whole transcript and record any gap in it.

    Chat history is read from the saved snapshot once the session has ended, so
    a snapshot of only the latest items would lose the rest. Pages are read
    newest first: when one fails, the items already read have no hole in them,
    and only the oldest are missing.
    """

    def saved(gap: str | None, **changes: Any) -> dict[str, Any]:
        return {**snapshot, **changes, TRANSCRIPT_GAP_KEY: gap}

    if snapshot.get("id") not in (None, session_id):
        return saved("transcript_mismatched")
    items = snapshot.get("items")
    if not isinstance(items, list):
        return saved("transcript_missing")
    if len(items) < OMNIGENT_SNAPSHOT_ITEM_LIMIT:
        return saved(None)
    newest_first: list[Any] = []
    after: str | None = None
    gap: str | None = "transcript_truncated"
    try:
        for _page in range(_MAX_OMNIGENT_TRANSCRIPT_PAGES):
            page = await _capture_read(
                partial(client.list_session_items, after=after),
                session_id,
                deadline=deadline,
            )
            entries, more = _listing_entries(page)
            if entries is None:
                gap = "transcript_unavailable"
                break
            newest_first.extend(entries)
            if not more:
                gap = None
                break
            after = str(page.get("last_id") or "")
            if not after:
                break
    except Exception as exc:
        _LOGGER.warning(
            "Omnigent transcript of session %s could not be read in full: %s",
            session_id,
            redact_sensitive_text(_compact_summary(exc, fallback="read failed")),
        )
        gap = "transcript_unavailable"
    if len(newest_first) < len(items):
        # The snapshot holds more than these pages returned, so it is the better
        # copy, and a listing that claims to be complete here is not believed.
        return saved(gap or "transcript_unavailable")
    return saved(gap, items=newest_first[::-1])


async def _read_skipped_usage(
    client: OmnigentHttpClient, session_id: str, *, deadline: float
) -> dict[str, Any]:
    """Return the usage that the turn's observation left out of its snapshot.

    Chat shows the cost of an ended session from its saved snapshot. A failed
    read returns nothing, so the snapshot keeps saying that usage is unknown.
    """

    try:
        session = await _capture_read(
            partial(
                client.get_session,
                include_items=False,
                include_liveness=False,
                include_usage=True,
                refresh_state=False,
            ),
            session_id,
            deadline=deadline,
        )
        return {name: session[name] for name in _SESSION_USAGE_FIELDS}
    except Exception as exc:
        _LOGGER.warning(
            "Omnigent usage of session %s could not be read: %s",
            session_id,
            redact_sensitive_text(_compact_summary(exc, fallback="read failed")),
        )
        return {}


def saved_transcript_gap(snapshot: Mapping[str, Any]) -> str | None:
    """Say why a saved transcript lacks its oldest items, or None if it is whole.

    Captures made before gaps were recorded kept only the session snapshot, so a
    full one may have been cut.
    """

    if TRANSCRIPT_GAP_KEY in snapshot:
        return snapshot[TRANSCRIPT_GAP_KEY]
    if len(snapshot["items"]) >= OMNIGENT_SNAPSHOT_ITEM_LIMIT:
        return TRANSCRIPT_UNVERIFIED
    return None


async def _list_session_subtree(
    client: OmnigentHttpClient, session_id: str, *, deadline: float
) -> dict[str, dict[str, Any]]:
    """List every session that deleting this one would delete with it.

    The child route hides an archived child and everything below it, and agents
    archive the children they close. The session list still names them, but only
    where the caller has a grant of its own, so both are read. A sub-agent
    mirrored from a native CLI has no such grant; see `delegated_child_sessions`.
    """

    page = await _capture_read(
        partial(
            client.list_session_child_sessions,
            limit=_MAX_OMNIGENT_CHILD_SESSIONS,
            descendants=True,
        ),
        session_id,
        deadline=deadline,
    )
    entries, more = _listing_entries(page)
    if (
        entries is None
        or more
        or not all(isinstance(item, dict) and item.get("id") for item in entries)
    ):
        raise OmnigentContractError("Omnigent child-session listing is incomplete")
    subtree = {str(item["id"]): item for item in entries}
    sessions: dict[str, dict[str, Any]] = {}
    after: str | None = None
    while True:
        page = await _capture_read(
            partial(client.list_sessions, kind="sub_agent", after=after),
            deadline=deadline,
        )
        entries, more = _listing_entries(page)
        if entries is None or not all(
            isinstance(item, dict) and item.get("id") and item.get("parent_session_id")
            for item in entries
        ):
            raise OmnigentContractError("Omnigent session listing is incomplete")
        known = len(sessions)
        sessions.update((str(item["id"]), item) for item in entries)
        if not more:
            break
        after = str(page.get("last_id") or "")
        if not after or len(sessions) == known:
            raise OmnigentContractError("Omnigent session listing did not advance")
    while found := {
        child: item
        for child, item in sessions.items()
        if child not in subtree
        and child != session_id
        and str(item["parent_session_id"]) in {session_id, *subtree}
    }:
        subtree.update(found)
    return subtree


async def _complete_child_snapshot(
    client: OmnigentHttpClient,
    session_id: str,
    snapshot: dict[str, Any],
    *,
    deadline: float,
) -> dict[str, Any]:
    """Return a child's whole transcript, or raise if anything would be lost."""

    snapshot = await _read_full_transcript(
        client, session_id, snapshot, deadline=deadline
    )
    if gap := snapshot[TRANSCRIPT_GAP_KEY]:
        raise OmnigentContractError(f"child session is incomplete: {gap}")
    files, more = _listing_entries(
        await _capture_read(client.list_session_files, session_id, deadline=deadline)
    )
    if files is None or files or more:
        raise OmnigentContractError("child session files are not captured")
    return snapshot


async def _capture_child_sessions(
    *,
    client: OmnigentHttpClient | None,
    artifact_gateway: OmnigentArtifactGateway,
    request: AgentExecutionRequest,
    session_id: str,
    children: ObservedChildSessions,
    final_snapshot: dict[str, Any],
    settings: CaptureSettings,
    manifest: dict[str, Any],
    refs: dict[str, str],
    deadline: float,
    read_listing: bool,
    before_deletion: bool,
) -> None:
    """Save each child session once, from every source that can name it.

    The stream names a child that was archived since, the listing one whose
    announcement was missed, and the transcript a native sub-agent that is both.
    A child stays recorded when its own session cannot be read. Only a capture
    before deletion follows the children's own sub-agents.
    """

    evidence_enabled = settings.enabled("evidence")
    save_children = settings.enabled("childSessions")
    for child in delegated_child_sessions(final_snapshot):
        children.observe(child, "transcript")
    listed: dict[str, Mapping[str, Any]] | None = None
    if (
        client is not None
        and session_id
        and evidence_enabled
        and (before_deletion or (save_children and read_listing))
    ):
        gap: str | None = None
        try:
            if before_deletion:
                listed = await _list_session_subtree(
                    client, session_id, deadline=deadline
                )
            else:
                page = await _capture_read(
                    partial(
                        client.list_session_child_sessions,
                        limit=_MAX_OMNIGENT_HARVEST_ITEMS,
                    ),
                    session_id,
                    deadline=min(
                        deadline, time.monotonic() + CHILD_LISTING_TIMEOUT_SECONDS
                    ),
                )
                rows, gap = listed_child_sessions(
                    page,
                    parent_session_id=session_id,
                    limit=_MAX_OMNIGENT_HARVEST_ITEMS,
                )
                listed = {row["id"]: row for row in rows}
        except Exception as exc:
            manifest["childSessionsUnavailable"] = _compact_summary(
                exc, fallback="child sessions unavailable"
            )
        for child, row in (listed or {}).items():
            children.observe(
                child,
                "child_listing",
                parent_session_id=str(row.get("parent_session_id") or ""),
                details=row,
            )
        _note_incomplete_listing(manifest, "childSessions", gap)
        if gap:
            listed = None
    # Without this, "no children" only means that none were seen.
    manifest["childSessionsListed"] = listed is not None
    if save_children and len(children):
        read_limit = (
            _MAX_OMNIGENT_CHILD_SESSIONS
            if before_deletion
            else _MAX_OMNIGENT_HARVEST_ITEMS
        )
        evidence: list[dict[str, Any]] = []
        pending = children.ids()
        for position, child in enumerate(pending):
            try:
                if client is None:
                    raise OmnigentContractError("Omnigent could not be reached.")
                if position >= read_limit:
                    raise OmnigentContractError(
                        f"At most {read_limit} child sessions are saved."
                    )
                snapshot = await _capture_read(
                    client.get_session, child, deadline=deadline
                )
                if before_deletion:
                    snapshot = await _complete_child_snapshot(
                        client, child, snapshot, deadline=deadline
                    )
                    # This loop then reaches the child's own sub-agents.
                    pending += [
                        nested
                        for nested in delegated_child_sessions(snapshot)
                        if children.observe(
                            nested, "transcript", parent_session_id=child
                        )
                    ]
            except Exception as exc:
                outcome = {
                    "unavailable": _compact_summary(
                        exc, fallback="child session snapshot unavailable"
                    )
                }
            else:
                children.describe(child, snapshot)
                outcome = {
                    "snapshotRef": await _capture_artifact_json(
                        artifact_gateway,
                        request,
                        refs,
                        key=f"childSessionSnapshotRef:{child}",
                        name=f"runtime.omnigent.child_sessions/{child}.json",
                        payload=snapshot,
                        link_type="runtime.omnigent.child_session.snapshot",
                    )
                }
            evidence.append({**children.evidence(child), **outcome})
        manifest["childSessionEvidence"] = evidence
        refs["childSessionsRef"] = await artifact_gateway.write_text(
            request=request,
            name="runtime.omnigent.child_sessions.jsonl",
            payload=_jsonl(evidence),
            link_type="runtime.omnigent.child_sessions",
            content_type="application/x-ndjson",
        )
        manifest["childSessionsRef"] = refs["childSessionsRef"]
    manifest["childSessions"] = len(children)


def _child_evidence_is_partial(manifest: Mapping[str, Any]) -> bool:
    return bool(
        manifest.get("childSessionsUnavailable")
        or manifest.get("childSessionsIncomplete")
        or any(
            item.get("unavailable")
            for item in manifest.get("childSessionEvidence") or []
        )
    )


def _missing_evidence(
    manifest: dict[str, Any],
    refs: dict[str, str],
    *,
    settings: CaptureSettings,
    resources_harvested: bool,
    transcript_gap: str | None,
) -> tuple[str, ...]:
    """Name every piece of required evidence that this capture did not save.

    File kinds the run's capture settings turned off are not required, and a
    server that cannot produce patches is not missing one. The conversation
    itself is always required: turning its capture off keeps the session.
    """

    if not settings.enabled("evidence"):
        return ("evidence_capture_disabled",)
    missing: list[str] = []
    if not settings.enabled("snapshots"):
        missing.append("snapshots_capture_disabled")
    elif "finalSnapshotRef" not in refs:
        missing.append("final_snapshot_missing")
    if manifest.get("childSessions") and not settings.enabled("childSessions"):
        missing.append("childSessions_capture_disabled")
    if transcript_gap:
        missing.append(transcript_gap)
    if not resources_harvested:
        missing.append("resources_not_harvested")
    for kind in ("changedFiles", "workspaceFiles", "sessionFiles", "workspaceDiffs"):
        if kind != "workspaceDiffs" and manifest.get(f"{kind}Unavailable"):
            missing.append(f"{kind}_unavailable")
        if any(
            item.get("unavailable") and item.get("changeStatus") != "deleted"
            for item in manifest.get(kind) or []
        ):
            missing.append(f"{kind}_content_unavailable")
    missing.extend(
        f"{kind}_{reason}"
        for kind, reason in sorted((manifest.get("incompleteListings") or {}).items())
    )
    if _child_evidence_is_partial(manifest):
        missing.append("childSessions_unavailable")
    return tuple(missing)


def _resource_path(item: dict[str, Any]) -> str:
    return (
        str(
            item.get("path")
            or item.get("file_path")
            or item.get("filePath")
            or item.get("relativePath")
            or item.get("name")
            or ""
        )
        .strip()
        .strip("/")
    )


def _session_file_id(item: dict[str, Any]) -> str:
    return str(
        item.get("id") or item.get("file_id") or item.get("fileId") or ""
    ).strip()


def _redacted_endpoint_url(value: str | None) -> str | None:
    candidate = str(value or "").strip()
    if not candidate:
        return None
    try:
        parsed = urlsplit(candidate)
    except ValueError:
        return "redacted"
    if not parsed.scheme or not parsed.hostname:
        return "redacted"
    host = parsed.hostname
    if parsed.port is not None:
        host = f"{host}:{parsed.port}"
    return urlunsplit((parsed.scheme, host, parsed.path.rstrip("/"), "", ""))


def _omnigent_endpoint_ref(request: AgentExecutionRequest) -> str:
    parameters = request.parameters if isinstance(request.parameters, dict) else {}
    omnigent = parameters.get("omnigent")
    if isinstance(omnigent, dict):
        endpoint_ref = str(omnigent.get("endpointRef") or "").strip()
        if endpoint_ref:
            return endpoint_ref
    return "default"


def _payload_digest(payload: Any) -> str | None:
    if payload is None:
        return None
    encoded = json.dumps(
        payload,
        sort_keys=True,
        default=str,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _artifact_ref_items(items: Any) -> list[dict[str, str]]:
    if not isinstance(items, list):
        return []
    refs: list[dict[str, str]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        artifact_ref = str(item.get("artifactRef") or "").strip()
        if not artifact_ref:
            continue
        path = str(item.get("path") or item.get("filename") or "").strip()
        compact = {"artifactRef": artifact_ref}
        if path:
            compact["path"] = path
        refs.append(compact)
    return refs


def _patch_evidence(manifest: dict[str, Any]) -> dict[str, Any]:
    diff_refs = _artifact_ref_items(manifest.get("workspaceDiffs"))
    evidence: dict[str, Any] = {
        "diffRefs": diff_refs,
        "patchUnavailable": bool(manifest.get("patchUnavailable", not diff_refs)),
    }
    diagnostics: list[dict[str, str]] = []
    if evidence["patchUnavailable"]:
        diagnostics.append(
            {
                "code": "omnigent_patch_unavailable",
                "message": (
                    "Omnigent patch evidence is unavailable; "
                    "see captured diff refs or diagnostics."
                ),
            }
        )
    unavailable = str(manifest.get("workspaceDiffsUnavailable") or "").strip()
    if unavailable:
        diagnostics.append(
            {
                "code": "omnigent_workspace_diffs_unavailable",
                "message": unavailable,
            }
        )
    if diagnostics:
        evidence["diagnostics"] = diagnostics
    return evidence


def _reconcile_changed_file_evidence(manifest: dict[str, Any]) -> None:
    """Durably associate each changed file with its harvested diff outcome."""

    diffs_by_path = {
        str(item.get("path") or ""): str(item.get("artifactRef") or "")
        for item in (manifest.get("workspaceDiffs") or [])
        if isinstance(item, dict) and item.get("path") and item.get("artifactRef")
    }
    unavailable = str(
        manifest.get("workspaceDiffsUnavailable")
        or "No diff artifact was published for this changed file."
    )
    for changed_file in manifest.get("changedFiles") or []:
        if not isinstance(changed_file, dict) or not changed_file.get("path"):
            continue
        diff_ref = diffs_by_path.get(str(changed_file["path"]))
        if diff_ref:
            changed_file["diffArtifactRef"] = diff_ref
            changed_file.pop("diffUnavailable", None)
        else:
            changed_file["diffUnavailable"] = unavailable


def _note_resource_events(
    sequence_by_path: dict[tuple[str, str], int], events: list[dict[str, Any]]
) -> None:
    """Remember which event first announced each changed or session file."""

    for event in events:
        event_type = str(event.get("type") or event.get("eventType") or "")
        if event_type not in {"resource.changed_file", "resource.session_file"}:
            continue
        data = event.get("data") if isinstance(event.get("data"), dict) else event
        path = _resource_path(data)
        sequence = event.get("sequence")
        if path and isinstance(sequence, int):
            sequence_by_path.setdefault((event_type, path), sequence)


def _associate_resource_events(
    manifest: dict[str, Any], sequence_by_path: Mapping[tuple[str, str], int]
) -> None:
    """Attach harvested files to the durable sequence of their announcing event."""

    for changed_file in manifest.get("changedFiles") or []:
        if not isinstance(changed_file, dict):
            continue
        sequence = sequence_by_path.get(
            ("resource.changed_file", str(changed_file.get("path") or ""))
        )
        if sequence is not None:
            changed_file["sourceEventSequence"] = sequence
    for session_file in manifest.get("sessionFiles") or []:
        if not isinstance(session_file, dict):
            continue
        sequence = sequence_by_path.get(
            ("resource.session_file", str(session_file.get("filename") or ""))
        )
        if sequence is not None:
            session_file["sourceEventSequence"] = sequence


def _capture_resource_groups(manifest: dict[str, Any]) -> list[dict[str, Any]]:
    """Project the manifest into stable UI-oriented evidence groups."""

    definitions = (
        ("changed_files", "Changed files", "changedFiles"),
        ("diffs", "Diffs", "workspaceDiffs"),
        ("workspace_files", "Workspace files", "workspaceFiles"),
        ("session_files", "Session files", "sessionFiles"),
        ("snapshots", "Snapshots", "snapshotEvidence"),
        ("logs_and_journals", "Logs and event journals", "journalEvidence"),
        ("diagnostics", "Diagnostics", "diagnosticEvidence"),
        ("manifests", "Capture and checkpoint manifests", "manifestEvidence"),
    )
    index_items = [
        {
            "label": label,
            "artifactRef": manifest[ref_key],
            "contentType": "application/json",
        }
        for label, ref_key in (
            ("Changed-file index", "changedFilesIndexRef"),
            ("Workspace-file index", "workspaceFilesIndexRef"),
            ("Session-file index", "sessionFilesIndexRef"),
        )
        if manifest.get(ref_key)
    ]
    groups: list[dict[str, Any]] = []
    for key, title, manifest_key in definitions:
        raw_items = manifest.get(manifest_key, [])
        items = list(raw_items) if isinstance(raw_items, list) else []
        if key == "manifests":
            items.extend(index_items)
        for state in ("unavailable", "incomplete"):
            if reason := manifest.get(f"{manifest_key}{state.title()}"):
                # First, because the panel shows only the start of a long group.
                items.insert(
                    0, {"label": f"{title} {state}", "unavailable": str(reason)}
                )
        groups.append({"groupKey": key, "title": title, "items": items})
    return groups


def _capture_resource_projection(manifest: dict[str, Any]) -> dict[str, Any]:
    """Build the bounded, artifact-ref-only projection consumed by Workflow Detail."""

    groups: list[dict[str, Any]] = []
    for group in _capture_resource_groups(manifest):
        resources: list[dict[str, Any]] = []
        # A full group also has a row that says what it is missing.
        for item in group["items"][: _MAX_OMNIGENT_HARVEST_ITEMS + 1]:
            if not isinstance(item, dict):
                continue
            artifact_ref = str(
                item.get("artifactRef") or item.get("snapshotRef") or ""
            ).strip()
            path = str(item.get("path") or item.get("filename") or "").strip()
            label = str(item.get("label") or path or group["title"]).strip()
            unavailable_reason = str(
                item.get("unavailable")
                or item.get("skipped")
                or item.get("diffUnavailable")
                or ""
            ).strip()
            resource: dict[str, Any] = {
                "label": label[:512],
                "status": (
                    "available"
                    if artifact_ref
                    else "unavailable" if unavailable_reason else "pending"
                ),
                "previewAvailable": bool(artifact_ref)
                and not artifact_ref.startswith("artifact://"),
                "downloadAvailable": bool(artifact_ref)
                and not artifact_ref.startswith("artifact://"),
            }
            for key in ("contentType", "sizeBytes", "sourceEventSequence"):
                if item.get(key) is not None:
                    resource[key] = item[key]
            if artifact_ref:
                resource["artifactRef"] = artifact_ref
            if path:
                resource["path"] = path[:512]
            if unavailable_reason:
                resource["unavailableReason"] = unavailable_reason[:512]
            related = [
                str(item[key])
                for key in ("metadataRef", "diffArtifactRef")
                if item.get(key)
            ]
            if related:
                resource["relatedArtifactRefs"] = related
            resources.append(resource)
        groups.append(
            {
                "groupKey": group["groupKey"],
                "title": group["title"],
                "resources": resources,
            }
        )
    completeness = dict(manifest.get("evidenceCompleteness") or {})
    return {
        "schemaVersion": _RESOURCE_PROJECTION_SCHEMA_VERSION,
        "completeness": completeness.get("status", "complete"),
        "unavailableReasons": dict(completeness.get("unavailableReasons") or {}),
        "groups": groups,
    }


class CapturedJournal(Protocol):
    """The event history a capture publishes, read again from where it is stored."""

    @property
    def event_count(self) -> int:
        """How many normalized events the history holds."""

    def read(self, kind: str) -> AsyncIterator[str]:
        """Yield the ``raw`` or ``normalized`` JSONL in order, in whole lines."""


def parse_jsonl(payload: str) -> list[dict[str, Any]]:
    """Parse a previously published journal without accepting non-object rows."""

    items: list[dict[str, Any]] = []
    for line in payload.splitlines():
        if not line.strip():
            continue
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            _LOGGER.warning("Skipping corrupted JSONL line in Omnigent journal")
            continue
        if isinstance(value, dict):
            items.append(value)
    return items


async def _build_capture_bundle_impl(
    *,
    client: OmnigentHttpClient | None,
    artifact_gateway: OmnigentArtifactGateway,
    request: AgentExecutionRequest,
    session_id: str,
    agent_id: str | None,
    initial_snapshot: dict[str, Any] | None,
    final_snapshot: dict[str, Any],
    first_message_request: dict[str, Any] | None,
    first_message_response: dict[str, Any] | None,
    first_message_posted: bool,
    first_message_response_identifiers: dict[str, str] | None,
    journal: CapturedJournal | None,
    terminal_status: str,
    diagnostics: dict[str, Any],
    harvest_resources: bool,
    external_state: dict[str, Any] | None = None,
    capture_policy: dict[str, Any] | None = None,
    before_deletion: bool = False,
) -> OmnigentCaptureBundle:
    """Publish one session's evidence.

    The whole transcript is saved, not only the bounded snapshot the caller
    judged the turn by. An unread part is recorded as a gap and never fails the
    capture. ``before_deletion`` makes the capture stand in for the provider's
    copy: it also saves the child sessions that a deletion removes, and reports
    any required evidence it could not save.
    """

    refs: dict[str, str] = {}
    settings = resolve_capture_settings(capture_policy)
    stream_enabled = settings.enabled("stream")
    evidence_enabled = settings.enabled("evidence")
    snapshots_enabled = settings.enabled("snapshots")
    # A chosen period applies to the evidence it was chosen for. The records
    # that recovery and diagnosis need are never shortened with it.
    recovery_gateway = artifact_gateway
    if settings.retention_days != DEFAULT_RETENTION_DAYS:
        recovery_gateway = artifact_gateway.with_retention(
            settings.recovery_retention_days
        )
        artifact_gateway = artifact_gateway.with_retention(settings.retention_days)
    before_deletion = before_deletion and client is not None and bool(session_id)
    bounded_snapshot = final_snapshot
    if snapshots_enabled and client is not None and session_id:
        snapshot_deadline = time.monotonic() + _OMNIGENT_HARVEST_TIMEOUT_SECONDS
        # A failure report without items claims no transcript, so it has no gap.
        if before_deletion or "items" in final_snapshot:
            final_snapshot = await _read_full_transcript(
                client, session_id, final_snapshot, deadline=snapshot_deadline
            )
        if final_snapshot.get("usage_included") is False:
            usage = await _read_skipped_usage(
                client, session_id, deadline=snapshot_deadline
            )
            final_snapshot = {**final_snapshot, **usage}
            bounded_snapshot = {**bounded_snapshot, **usage}
    if evidence_enabled and first_message_request is not None:
        await _capture_artifact_json(
            artifact_gateway,
            request,
            refs,
            key="firstMessageRequestRef",
            name="input.omnigent.first_message.request.json",
            payload=first_message_request,
            link_type="input.omnigent.first_message.request",
        )
    if evidence_enabled and first_message_response is not None:
        await _capture_artifact_json(
            artifact_gateway,
            request,
            refs,
            key="firstMessageResponseRef",
            name="input.omnigent.first_message.response.json",
            payload=first_message_response,
            link_type="input.omnigent.first_message.response",
        )
    if snapshots_enabled and initial_snapshot is not None:
        await _capture_artifact_json(
            artifact_gateway,
            request,
            refs,
            key="initialSnapshotRef",
            name="runtime.omnigent.snapshot.initial.json",
            payload=initial_snapshot,
            link_type="runtime.omnigent.snapshot.initial",
        )
    children = ObservedChildSessions(session_id)
    announced: dict[tuple[str, str], int] = {}

    async def journal_pieces(
        kind: str, observe: Callable[[list[dict[str, Any]]], None]
    ) -> AsyncIterator[str]:
        # One pass both saves the history and finds what the rest of the
        # capture needs from it, so neither has to hold it.
        if journal is not None:
            async for piece in journal.read(kind):
                observe(parse_jsonl(piece))
                yield piece

    # The journal redacts secret-like fields before it keeps an event (§16 rule 5).
    for kind, ref_key, observe in (
        ("raw", "rawSseStreamRef", children.observe_events),
        (
            "normalized",
            "normalizedEventStreamRef",
            partial(_note_resource_events, announced),
        ),
    ):
        pieces = journal_pieces(kind, observe)
        if not stream_enabled:
            async for _piece in pieces:
                pass
            continue
        refs[ref_key] = await artifact_gateway.write_pieces(
            request=request,
            name=f"runtime.omnigent.sse.{kind}.jsonl",
            pieces=pieces,
            link_type=f"runtime.omnigent.sse.{kind}",
            content_type="application/x-ndjson",
        )
    if snapshots_enabled:
        save_final_snapshot = partial(
            _capture_artifact_json,
            artifact_gateway,
            request,
            refs,
            key="finalSnapshotRef",
            name="output.omnigent.snapshot.final.json",
            link_type="output.omnigent.snapshot.final",
        )
        try:
            await save_final_snapshot(payload=final_snapshot)
        except TemporalArtifactValidationError:
            # A store without multipart uploads refuses large artifacts.
            if final_snapshot.get("items") is bounded_snapshot.get("items"):
                raise
            final_snapshot = {
                **bounded_snapshot,
                TRANSCRIPT_GAP_KEY: "transcript_too_large",
            }
            await save_final_snapshot(payload=final_snapshot)
    transcript_gap = final_snapshot.get(TRANSCRIPT_GAP_KEY)
    manifest: dict[str, Any] = {
        "schemaVersion": _CAPTURE_MANIFEST_SCHEMA_VERSION,
        "sourceIssue": "MoonLadderStudios/MoonMind#3365",
        "provider": "omnigent",
        "omnigentSessionId": session_id,
        "omnigentAgentId": agent_id,
        "terminalStatus": terminal_status,
        "artifactRefs": refs,
        "patchUnavailable": True,
        "capturePolicy": {
            "requested": dict(capture_policy or {}),
            **settings.as_manifest(),
            "limits": {
                "maxListEntries": _MAX_OMNIGENT_HARVEST_ITEMS,
                "maxHarvestedFiles": _MAX_OMNIGENT_HARVEST_ITEMS,
                "maxContentBytes": _MAX_OMNIGENT_CONTENT_BYTES,
                "maxTotalBytes": _MAX_OMNIGENT_HARVEST_BYTES,
                "maxPreviewBytes": _MAX_OMNIGENT_PREVIEW_BYTES,
            },
            "supportedContentTypes": [
                "text/*",
                "application/json",
                "application/octet-stream",
            ],
            "binaryHandling": "metadata_and_authorized_download; preview_when_supported",
            "timeoutSeconds": _OMNIGENT_HARVEST_TIMEOUT_SECONDS,
            "retry": {"maxAttempts": _OMNIGENT_HARVEST_MAX_ATTEMPTS},
            "optionalEvidenceFailureIsFatal": settings.enabled("requireFullEvidence"),
        },
    }
    if transcript_gap:
        manifest["transcriptUnavailable"] = transcript_gap
    # All remote evidence shares the declared capture deadline. Artifact
    # publication remains outside its cancellation scope and keeps saved work.
    harvest_deadline = time.monotonic() + _OMNIGENT_HARVEST_TIMEOUT_SECONDS
    await _capture_child_sessions(
        client=client,
        artifact_gateway=artifact_gateway,
        request=request,
        session_id=session_id,
        children=children,
        final_snapshot=final_snapshot,
        settings=settings,
        manifest=manifest,
        refs=refs,
        deadline=harvest_deadline,
        read_listing=harvest_resources,
        before_deletion=before_deletion,
    )
    resources_harvested = bool(
        evidence_enabled and harvest_resources and client is not None and session_id
    )
    if resources_harvested:
        budget = _HarvestBudget(harvest_deadline, _MAX_OMNIGENT_HARVEST_BYTES)
        saved_files: dict[str, _SavedFile] = {}
        changed_items: list[dict[str, Any]] = []
        if settings.enabled("changedFiles"):
            changed_items = await _harvest_changed_files(
                client=client,
                artifact_gateway=artifact_gateway,
                request=request,
                session_id=session_id,
                manifest=manifest,
                refs=refs,
                budget=budget,
                saved_files=saved_files,
            )
        if settings.enabled("workspaceFiles"):
            await _harvest_workspace_files(
                client=client,
                artifact_gateway=artifact_gateway,
                request=request,
                session_id=session_id,
                manifest=manifest,
                refs=refs,
                budget=budget,
                saved_files=(
                    saved_files
                    if _session_has_settled(
                        session_id, terminal_status, bounded_snapshot
                    )
                    else {}
                ),
            )
        if settings.enabled("workspaceDiffs"):
            await _harvest_workspace_diffs(
                client=client,
                artifact_gateway=artifact_gateway,
                request=request,
                session_id=session_id,
                changed_items=changed_items,
                manifest=manifest,
                refs=refs,
                budget=budget,
            )
        if settings.enabled("sessionFiles"):
            await _harvest_session_files(
                client=client,
                artifact_gateway=artifact_gateway,
                request=request,
                session_id=session_id,
                manifest=manifest,
                refs=refs,
                budget=budget,
            )
    _associate_resource_events(manifest, announced)
    _reconcile_changed_file_evidence(manifest)
    optional_harvest_failed = _optional_resource_harvest_failed(manifest)
    require_full_evidence = settings.enabled("requireFullEvidence")
    resource_harvest_failure_class: str | None = None
    if optional_harvest_failed:
        resource_harvest_failure_class = classify_omnigent_failure(
            OmnigentFailureReason.OPTIONAL_RESOURCE_HARVEST_FAILED,
            require_full_evidence=require_full_evidence,
        )
        manifest["optionalResourceHarvest"] = {
            "failed": True,
            "requireFullEvidence": require_full_evidence,
            "outcome": (
                "required_evidence_missing"
                if resource_harvest_failure_class
                else "completed_with_diagnostics"
            ),
            "failureClass": resource_harvest_failure_class,
        }
    missing_evidence: tuple[str, ...] | None = None
    if before_deletion:
        missing_evidence = _missing_evidence(
            manifest,
            refs,
            settings=settings,
            resources_harvested=resources_harvested,
            transcript_gap=transcript_gap,
        )
        manifest["missingEvidenceForDeletion"] = list(missing_evidence)
    unavailable_reasons = {
        key: value
        for key, value in manifest.items()
        if key.endswith(("Unavailable", "Incomplete")) and value
    }
    manifest["evidenceCompleteness"] = {
        "status": (
            "required_missing"
            if resource_harvest_failure_class
            else (
                "degraded"
                if optional_harvest_failed
                or transcript_gap
                or _child_evidence_is_partial(manifest)
                else "complete"
            )
        ),
        "unavailableReasons": unavailable_reasons,
    }
    diagnostics_payload = {
        "provider": "omnigent",
        "omnigentSessionId": session_id,
        "terminalStatus": terminal_status,
        "diagnostics": diagnostics,
        "captureManifest": manifest,
    }
    diagnostics_ref = await _capture_artifact_json(
        recovery_gateway,
        request,
        refs,
        key="diagnosticsRef",
        name="diagnostics.omnigent.json",
        payload=diagnostics_payload,
        link_type="diagnostics.omnigent",
    )
    manifest["snapshotEvidence"] = [
        {"label": label, "artifactRef": refs[ref_key]}
        for label, ref_key in (
            ("Initial session snapshot", "initialSnapshotRef"),
            ("Final session snapshot", "finalSnapshotRef"),
        )
        if ref_key in refs
    ] + list(manifest.get("childSessionEvidence", []))
    manifest["journalEvidence"] = [
        {"label": label, "artifactRef": refs[ref_key]}
        for label, ref_key in (
            ("Raw event journal", "rawSseStreamRef"),
            ("Normalized event journal", "normalizedEventStreamRef"),
            ("Child-session journal", "childSessionsRef"),
        )
        if ref_key in refs
    ]
    manifest["diagnosticEvidence"] = [
        {"label": "Capture diagnostics", "artifactRef": diagnostics_ref}
    ]
    if external_state is not None:
        first_message_state = dict(external_state.get("firstMessage", {}))
        first_message_state.setdefault("requestRef", refs.get("firstMessageRequestRef"))
        first_message_state.setdefault(
            "responseRef", refs.get("firstMessageResponseRef")
        )
        first_message_state["posted"] = (
            first_message_posted or first_message_response is not None
        )
        if first_message_response_identifiers:
            first_message_state["responseIdentifiers"] = dict(
                first_message_response_identifiers
            )
        external_state_payload = {
            "sourceIssue": "MM-1077",
            "provider": "omnigent",
            "checkpointKind": "external_state_ref",
            "endpointRef": external_state.get("endpointRef"),
            "endpoint": {
                "endpointRef": _omnigent_endpoint_ref(request),
                "serverUrl": _redacted_endpoint_url(resolved_server_url()),
            },
            "correlation": {
                "correlationId": request.correlation_id,
                "idempotencyKey": request.idempotency_key,
                "omnigentSessionId": session_id,
                "omnigentAgentId": agent_id,
            },
            "omnigentSessionId": session_id,
            "providerProfileId": external_state.get("providerProfileId"),
            "credentialGeneration": external_state.get("credentialGeneration"),
            "providerLeaseRef": external_state.get("providerLeaseRef"),
            "hostBindingRef": external_state.get("hostBindingRef"),
            "hostLeaseRef": external_state.get("hostLeaseRef"),
            "omnigentHostId": external_state.get("omnigentHostId"),
            "bridgeSessionId": external_state.get("bridgeSessionId"),
            "omnigentAgentId": agent_id,
            "terminalStatus": terminal_status,
            "lastCommittedBridgeEventCursor": (
                str(journal.event_count)
                if journal is not None and journal.event_count
                else None
            ),
            "firstMessage": first_message_state,
            "retry": external_state.get("retry", {}),
            "terminalReconciliation": external_state.get("terminalReconciliation"),
            "observationDiagnostics": external_state.get("observationDiagnostics"),
            "reattachState": {
                "idempotencyKey": request.idempotency_key,
                "initialSnapshotRef": refs.get("initialSnapshotRef"),
                "initialSnapshotObserved": initial_snapshot is not None,
            },
            "streamRefs": {
                "rawSseStreamRef": refs.get("rawSseStreamRef"),
                "normalizedEventStreamRef": refs.get("normalizedEventStreamRef"),
            },
            "snapshotRefs": {
                "initialSnapshotRef": refs.get("initialSnapshotRef"),
                "finalSnapshotRef": refs.get("finalSnapshotRef"),
            },
            "terminalResultRefs": {
                "outputRefs": [
                    ref
                    for ref in (
                        refs.get("finalSnapshotRef"),
                        refs.get("normalizedEventStreamRef"),
                    )
                    if ref
                ],
                "finalSnapshotRef": refs.get("finalSnapshotRef"),
                "diagnosticsRef": diagnostics_ref,
                "terminalStatus": terminal_status,
            },
            "patchEvidence": _patch_evidence(manifest),
            "artifactRefs": {
                key: refs[key]
                for key in (
                    "initialSnapshotRef",
                    "finalSnapshotRef",
                    "rawSseStreamRef",
                    "normalizedEventStreamRef",
                    "diagnosticsRef",
                )
                if key in refs
            },
        }
        external_state_payload = {
            key: value
            for key, value in external_state_payload.items()
            if value is not None
        }
        external_state_ref = await _capture_artifact_json(
            recovery_gateway,
            request,
            refs,
            key="externalStateRef",
            name="checkpoint.omnigent.external_state.json",
            payload=external_state_payload,
            link_type="checkpoint.omnigent.external_state_ref",
        )
        manifest["externalStateRef"] = external_state_ref
    manifest["manifestEvidence"] = [
        {
            "label": "External-state checkpoint",
            "artifactRef": refs["externalStateRef"],
        }
        for _ in (0,)
        if "externalStateRef" in refs
    ]
    manifest["resourceGroups"] = _capture_resource_groups(manifest)
    manifest_ref = await _capture_artifact_json(
        recovery_gateway,
        request,
        refs,
        key="captureManifestRef",
        name="output.omnigent.capture_manifest.json",
        payload=manifest,
        link_type="output.omnigent.capture_manifest",
    )
    resource_projection = _capture_resource_projection(manifest)
    manifest_group = next(
        group
        for group in resource_projection["groups"]
        if group["groupKey"] == "manifests"
    )
    manifest_group["resources"].append(
        {
            "label": "Capture manifest",
            "artifactRef": manifest_ref,
            "status": "available",
            "previewAvailable": True,
            "downloadAvailable": True,
        }
    )
    metadata_refs = {"captureManifestRef": manifest_ref}
    for key in (
        "rawSseStreamRef",
        "normalizedEventStreamRef",
        "finalSnapshotRef",
    ):
        if key in refs:
            metadata_refs[key] = refs[key]
    if "externalStateRef" in refs:
        metadata_refs["externalStateRef"] = refs["externalStateRef"]
        metadata_refs["checkpointKind"] = "external_state_ref"
    for optional_key in (
        "firstMessageRequestRef",
        "firstMessageResponseRef",
        "initialSnapshotRef",
        "changedFilesIndexRef",
        "workspaceFilesIndexRef",
        "sessionFilesIndexRef",
        "childSessionsRef",
        "externalStateRef",
    ):
        if optional_key in refs:
            metadata_refs[optional_key] = refs[optional_key]
    output_refs = [
        ref
        for ref in (
            refs.get("finalSnapshotRef"),
            refs.get("normalizedEventStreamRef"),
            manifest_ref,
        )
        if ref
    ]
    return OmnigentCaptureBundle(
        output_refs=output_refs,
        diagnostics_ref=diagnostics_ref,
        capture_manifest_ref=manifest_ref,
        external_state_ref=refs.get("externalStateRef", ""),
        metadata_refs=metadata_refs,
        optional_harvest_failed=optional_harvest_failed,
        resource_harvest_failure_class=resource_harvest_failure_class,
        resource_projection=resource_projection,
        missing_evidence=missing_evidence,
        last_item_id=last_session_item_id(final_snapshot),
    )


def last_session_item_id(snapshot: Any) -> str | None:
    """Identify how far a session's transcript had reached in this snapshot."""

    items = snapshot.get("items") if isinstance(snapshot, Mapping) else None
    last = items[-1] if isinstance(items, list) and items else None
    return str(last.get("id") or "") or None if isinstance(last, Mapping) else None


async def _build_capture_bundle(**kwargs: Any) -> OmnigentCaptureBundle:
    """Harvest and publish evidence at one observable Activity-side boundary."""

    started = time.monotonic()
    with control_plane_spans.omnigent_span(
        control_plane_spans.EVIDENCE_HARVEST,
        runtime="omnigent",
        provider_status_class=str(kwargs.get("terminal_status") or "unknown"),
    ):
        bundle = await _build_capture_bundle_impl(**kwargs)
    elapsed = time.monotonic() - started
    control_plane_metrics.observe(
        control_plane_metrics.EVIDENCE_HARVEST_LATENCY, elapsed
    )
    control_plane_metrics.observe(
        control_plane_metrics.EVIDENCE_PUBLICATION_LATENCY, elapsed
    )
    return bundle


def _jsonl(events: list[dict[str, Any]]) -> str:
    return "".join(
        json.dumps(event, sort_keys=True, default=str, separators=(",", ":")) + "\n"
        for event in events
    )


__all__ = [
    "LocalOmnigentArtifactGateway",
    "OmnigentArtifactError",
    "OmnigentArtifactGateway",
    "OmnigentCaptureBundle",
    "OmnigentContractError",
    "build_omnigent_terminal_refs",
    "build_omnigent_result",
    "last_session_item_id",
    "parse_jsonl",
    "saved_transcript_gap",
    "_build_capture_bundle",
    "_compact_summary",
]
