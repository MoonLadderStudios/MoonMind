"""Server-owned Checkpoint Branch turn execution boundary.

The owner validates every persisted authority input, allocates the semantic
runtime identities, persists them, and only then starts the durable Temporal
workflow that dispatches the canonical Omnigent AgentRun.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
from collections.abc import Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, AsyncIterator

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from temporalio.common import WorkflowIDReusePolicy

from api_service.db.base import async_session_maker
from api_service.db.models import (
    ManagedAgentProviderProfile,
    OmnigentAgentProfileUsage,
    ProviderProfileAuthState,
    TemporalArtifact,
    TemporalArtifactRetentionClass,
    TemporalArtifactStatus,
    TemporalExecutionCanonicalRecord,
    WorkflowCheckpointBranch,
    WorkflowCheckpointBranchArtifact,
    WorkflowCheckpointBranchGitBinding,
    WorkflowCheckpointBranchTurn,
)
from api_service.services.assessment_engagements import AUTHORITY_KEYS
from api_service.services.checkpoint_branch_service import (
    CheckpointBranchService,
    build_branch_turn_launch_idempotency_key,
)
from api_service.services.omnigent_agent_profile_selection import (
    compile_agent_profile_snapshot_parameters,
)
from api_service.services.omnigent_policies import OmnigentPolicyService
from moonmind.config.settings import settings
from moonmind.omnigent.checkpoints import (
    materialize_cold_restore_inputs,
    validate_restore_material,
)
from moonmind.omnigent.codex_execution_decisions import (
    compile_follow_up_retrieval_policy,
    enforce_required_follow_up_retrieval,
)
from moonmind.omnigent.workspace_publication import (
    BranchPublishModeError,
    branch_publish_mode_for_destination,
    compile_branch_publish_mode,
)
from moonmind.provider_profiles.ownership import load_own_profile
from moonmind.schemas.agent_runtime_models import AgentExecutionRequest
from moonmind.schemas.checkpoint_branch_models import CheckpointBranchTurnLaunchRequest
from moonmind.schemas.temporal_models import StepExecutionCheckpointModel
from moonmind.security.run_access import owner_search_attributes
from moonmind.workflows import (
    get_temporal_artifact_repository,
    get_temporal_artifact_service,
)
from moonmind.workflows.temporal.artifacts import (
    ArtifactTransactionOwnership,
    ArtifactAccessContext,
    LocalTemporalArtifactStore,
    TemporalArtifactService,
)
from moonmind.workflows.temporal.client import TemporalClientAdapter

WORKFLOW_TYPE = "MoonMind.CheckpointBranchTurn"
_STEP_EXECUTION_ID_MAX_LENGTH = 255


def get_checkpoint_branch_artifact_service(
    session: AsyncSession,
    *,
    transaction_ownership: ArtifactTransactionOwnership = ArtifactTransactionOwnership.STANDALONE,
) -> TemporalArtifactService:
    """Use hermetic local storage in the repository's explicit test mode."""

    if settings.workflow.test_mode:
        return TemporalArtifactService(
            get_temporal_artifact_repository(session),
            store=LocalTemporalArtifactStore(settings.workflow.temporal_artifact_root),
            transaction_ownership=transaction_ownership,
        )
    return get_temporal_artifact_service(
        session, transaction_ownership=transaction_ownership
    )


class CheckpointBranchTurnLaunchError(ValueError):
    """Launch failure, including an uncertain start after a durable claim."""

    def __init__(
        self,
        code: str,
        reason: str,
        *,
        claimed_execution: Mapping[str, str | None] | None = None,
    ) -> None:
        super().__init__(reason)
        self.code = code
        self.reason = reason
        self.claimed_execution = dict(claimed_execution or {})


def _reject_unreviewed_assessment_branch(
    source: TemporalExecutionCanonicalRecord,
) -> None:
    """A fresh branch's instructions are not covered by its source's review."""

    parameters = getattr(source, "parameters", None) or {}
    # Consult canonical admission, never branch/model metadata. Even partial
    # or malformed retained authority must not become an unrestricted turn.
    # The branch launch contract has no changed-plan review input, so copying
    # the old scope alone cannot authorize this successor's new instructions.
    if any(parameters.get(key) is not None for key in AUTHORITY_KEYS):
        raise CheckpointBranchTurnLaunchError(
            "assessment_review_required",
            "Checkpoint Branch turns cannot reuse an assessment review for new "
            "instructions. Use Create to review and start the changed assessment "
            "with a saved authorization.",
        )


@dataclass(frozen=True, slots=True)
class BranchTurnExecutionIdentity:
    workflow_id: str
    semantic_run_id: str
    logical_step_id: str
    execution_ordinal: int
    step_execution_id: str
    agent_run_workflow_id: str


def build_branch_turn_execution_identity(
    *, branch_id: str, branch_turn_id: str, logical_step_id: str, ordinal: int
) -> BranchTurnExecutionIdentity:
    """Allocate replay-stable server identities for one semantic turn."""

    if ordinal < 1:
        raise ValueError("branch turn execution ordinal must be positive")
    owner_workflow_id = f"checkpoint-branch-turn:{branch_turn_id}"
    semantic_run_id = f"branch-turn-{branch_turn_id}"
    step_execution_id = (
        f"{owner_workflow_id}:{semantic_run_id}:{logical_step_id}:"
        f"execution:{ordinal}"
    )
    if len(step_execution_id) > _STEP_EXECUTION_ID_MAX_LENGTH:
        # Preserve the readable identity while it fits. Oversized public
        # logical-step values use stable digest tokens so the composed identity
        # remains valid for the durable 255-character column.
        turn_token = hashlib.sha256(branch_turn_id.encode()).hexdigest()[:16]
        owner_workflow_id = f"checkpoint-branch-turn:{turn_token}"
        semantic_run_id = f"branch-turn-{turn_token}"
        fixed_length = len(
            f"{owner_workflow_id}:{semantic_run_id}::execution:{ordinal}"
        )
        logical_limit = _STEP_EXECUTION_ID_MAX_LENGTH - fixed_length
        if logical_limit < 18:
            raise ValueError("branch turn identity cannot fit durable storage")
        if len(logical_step_id) > logical_limit:
            logical_digest = hashlib.sha256(logical_step_id.encode()).hexdigest()[:16]
            logical_step_id = (
                f"{logical_step_id[: logical_limit - 17]}-{logical_digest}"
            )
        step_execution_id = (
            f"{owner_workflow_id}:{semantic_run_id}:{logical_step_id}:"
            f"execution:{ordinal}"
        )
    return BranchTurnExecutionIdentity(
        workflow_id=owner_workflow_id,
        semantic_run_id=semantic_run_id,
        logical_step_id=logical_step_id,
        execution_ordinal=ordinal,
        step_execution_id=step_execution_id,
        agent_run_workflow_id=f"checkpoint-branch-agent:{branch_id}:{branch_turn_id}",
    )


def checkpoint_branch_turn_owner_operational() -> bool:
    """Return readiness from the exact production workflow/activity registry."""

    from moonmind.workflows.temporal.activity_catalog import (
        build_default_activity_catalog,
    )
    from moonmind.workflows.temporal.workflow_registry import (
        workflow_fleet_activity_handlers,
        workflow_fleet_workflow_types,
    )

    required_activities = {
        "checkpoint_branch.turn.mark_running",
        "checkpoint_branch.turn.persist_terminal",
        "checkpoint_branch.turn.persist_terminal_rejection",
    }
    try:
        workflow_types = set(workflow_fleet_workflow_types(settings.temporal))
        catalog = build_default_activity_catalog(settings.temporal)
        for activity_type in required_activities:
            catalog.resolve_activity(activity_type)
        registered_handlers = {
            str(
                getattr(
                    getattr(handler, "__temporal_activity_definition", None),
                    "name",
                    "",
                )
            )
            for handler in workflow_fleet_activity_handlers()
        }
    except Exception:
        return False
    return (
        WORKFLOW_TYPE in workflow_types
        and required_activities <= registered_handlers
    )


def _sha256(payload: bytes) -> str:
    return f"sha256:{hashlib.sha256(payload).hexdigest()}"


def _normalize_publish_mode_spellings(node: Any) -> Any:
    """Canonicalize every ``publishMode`` spelling in a decoded payload."""

    if isinstance(node, Mapping):
        normalized: dict[Any, Any] = {}
        for key, value in node.items():
            if key == "publishMode" and isinstance(value, str):
                try:
                    normalized[key] = compile_branch_publish_mode(value)
                except BranchPublishModeError:
                    normalized[key] = value
            else:
                normalized[key] = _normalize_publish_mode_spellings(value)
        return normalized
    if isinstance(node, list):
        return [_normalize_publish_mode_spellings(item) for item in node]
    return node


def _launch_retry_payloads_equivalent(existing: bytes, candidate: bytes) -> bool:
    """Decide whether a retry payload reattaches to an owned artifact.

    Turns launched before the destination-spelling handoff stored the
    canonical ``pull_request`` spelling in their owned launch artifacts;
    retries running the new code serialize ``pr`` for the same authorized
    intent. The bytes differ but the publication grant is identical, so an
    idempotent retry must reattach to the already-owned artifact instead of
    raising ``launch_artifact_conflict``. Any other difference still fails
    closed.
    """

    if existing == candidate:
        return True
    try:
        old_doc = json.loads(existing)
        new_doc = json.loads(candidate)
    except (ValueError, UnicodeDecodeError):
        return False
    return _normalize_publish_mode_spellings(old_doc) == (
        _normalize_publish_mode_spellings(new_doc)
    )


def _canonical_follow_up_retrieval(value: Any) -> dict[str, Any] | None:
    """Normalize legacy budget spelling before compiling the runtime request."""

    if not isinstance(value, Mapping):
        return None
    normalized = dict(value)
    budgets = normalized.pop("budgets", None)
    if isinstance(budgets, Mapping):
        tokens = budgets.get("tokens")
        latency_ms = budgets.get("latency_ms")
        if (
            "maxContextTokens" not in normalized
            and isinstance(tokens, int)
            and not isinstance(tokens, bool)
            and tokens > 0
        ):
            normalized["maxContextTokens"] = tokens
        if (
            "latencyMs" not in normalized
            and isinstance(latency_ms, int)
            and not isinstance(latency_ms, bool)
            and latency_ms > 0
        ):
            normalized["latencyMs"] = latency_ms
    return normalized


def _artifact_id(ref: str, *, field_name: str) -> str:
    value = str(ref or "").strip()
    if not value.startswith("artifact://") or not value.removeprefix("artifact://"):
        raise CheckpointBranchTurnLaunchError(
            "authority_ref_invalid", f"{field_name} must be a durable artifact ref"
        )
    return value.removeprefix("artifact://")


def validate_checkpoint_branch_instruction_authority(
    *,
    branch: WorkflowCheckpointBranch,
    turn: WorkflowCheckpointBranchTurn,
    request: AgentExecutionRequest,
) -> BranchTurnExecutionIdentity:
    """Match one stored instruction to the turn's server-created Step.

    Request refs and prepared inputs are consistency checks, never grants.
    The durable turn and the existing owner identity builder supply authority.
    """

    step = request.step_execution
    if step is None:
        raise CheckpointBranchTurnLaunchError(
            "instruction_authority_mismatch", "branch instruction has no created Step"
        )
    identity = build_branch_turn_execution_identity(
        branch_id=branch.branch_id,
        branch_turn_id=turn.branch_turn_id,
        logical_step_id=branch.logical_step_id or "checkpoint-branch",
        ordinal=step.execution_ordinal,
    )
    claim = turn.diagnostics or {}
    step_branch = step.branch or {}
    if (
        turn.branch_id != branch.branch_id
        or claim.get("executionOwner") != WORKFLOW_TYPE
        or claim.get("executionWorkflowId") != identity.workflow_id
        or turn.created_step_execution_id != identity.step_execution_id
        or turn.runtime_agent_run_id != identity.agent_run_workflow_id
        or step.workflow_id != identity.workflow_id
        or step.run_id != identity.semantic_run_id
        or step.logical_step_id != identity.logical_step_id
        or step.step_execution_id != identity.step_execution_id
        or step_branch.get("branchId") != branch.branch_id
        or step_branch.get("branchTurnId") != turn.branch_turn_id
        or request.instruction_ref != turn.instruction_ref
        or turn.instruction_ref not in step.prepared_input_refs
    ):
        raise CheckpointBranchTurnLaunchError(
            "instruction_authority_mismatch",
            "branch instruction does not match the recorded turn and created Step",
        )
    _artifact_id(turn.instruction_ref, field_name="instructionRef")
    return identity


async def admit_checkpoint_branch_turn_instruction(
    *,
    branch: WorkflowCheckpointBranch,
    turn: WorkflowCheckpointBranchTurn,
    request: AgentExecutionRequest,
    artifacts: TemporalArtifactService,
    principal: str,
    namespace: str,
) -> None:
    """Admit only the verified instruction at an existing branch-owner boundary.

    Launch/relaunch and fenced terminal retention call this with their durable
    graph and stored request. Retained turns can recover the missing link
    without changing artifact provenance or accepting parameter-derived refs.
    """

    identity = validate_checkpoint_branch_instruction_authority(
        branch=branch, turn=turn, request=request
    )
    if turn.instruction_ref.startswith("artifact://omnigent/"):
        # Existing local refs retain their guarded read/promotion path; they
        # have no Temporal row to link. Keep the same exact-byte validation.
        from moonmind.omnigent.bridge_artifacts import LocalOmnigentArtifactGateway

        payload = await LocalOmnigentArtifactGateway().read_bytes(turn.instruction_ref)
        if _sha256(payload) != turn.instruction_digest:
            raise CheckpointBranchTurnLaunchError(
                "instruction_digest_mismatch", "branch instruction bytes changed"
            )
        return
    artifact_id = _artifact_id(turn.instruction_ref, field_name="instructionRef")
    repository = artifacts._repository
    artifact = await repository.get_artifact_for_update(artifact_id)
    if (
        artifact.status is not TemporalArtifactStatus.COMPLETE
        or not artifact.sha256
        or turn.instruction_digest != f"sha256:{artifact.sha256}"
    ):
        raise CheckpointBranchTurnLaunchError(
            "instruction_digest_mismatch", "recorded branch instructions changed"
        )
    consumer = "service:checkpoint-branch-turn"
    # Admission is not raw-data authority. Apply the artifact owner's existing
    # raw/quarantine gates as the actual consumer before adding a link.
    await artifacts._assert_artifact_raw_access(
        artifact,
        access=ArtifactAccessContext.for_execution(
            identity.workflow_id, principal=consumer
        ),
    )
    # The durable turn authorizes only these exact bytes. Validate the locked
    # row's storage object before link_artifact commits any delegation. The row
    # lock protects this preflight from lifecycle deletion; it needs no claim.
    payload = await asyncio.get_running_loop().run_in_executor(
        None, artifacts._store.read_bytes, artifact.storage_key
    )
    if _sha256(payload) != turn.instruction_digest:
        raise CheckpointBranchTurnLaunchError(
            "instruction_digest_mismatch", "branch instruction bytes changed"
        )
    link_type = "input.branch_turn.instructions.md"
    if not any(
        link.namespace == namespace
        and link.workflow_id == identity.workflow_id
        and link.run_id == identity.semantic_run_id
        and link.link_type == link_type
        for link in await repository.list_links(artifact_id)
    ):
        await artifacts.link_artifact(
            artifact_id=artifact_id,
            principal=principal,
            execution_ref={
                "namespace": namespace,
                "workflow_id": identity.workflow_id,
                "run_id": identity.semantic_run_id,
                "link_type": link_type,
            },
        )
    _artifact, payload = await artifacts.read(
        artifact_id=artifact_id,
        access=ArtifactAccessContext.for_execution(
            identity.workflow_id, principal=consumer
        ),
    )
    if _sha256(payload) != turn.instruction_digest:
        raise CheckpointBranchTurnLaunchError(
            "instruction_digest_mismatch", "branch instruction bytes changed"
        )


class CheckpointBranchTurnExecutionOwner:
    """Validate, claim, and dispatch exactly one Checkpoint Branch turn."""

    def __init__(
        self,
        session: AsyncSession,
        *,
        principal: str,
        access: ArtifactAccessContext,
        client: TemporalClientAdapter | None = None,
        artifact_service: TemporalArtifactService | None = None,
        turn_command_service: Any | None = None,
    ) -> None:
        self._session = session
        self._principal = principal
        self._access = ArtifactAccessContext.require(access)
        self._client = client or TemporalClientAdapter()
        # Production artifact writes use their own short transaction.  The
        # owner session can therefore retain its branch-turn row lock across
        # artifact commits and serialize simultaneous launch requests.  Tests
        # may inject the real boundary fake directly.
        self._artifacts = artifact_service
        self._artifact_link: dict[str, Any] | None = None
        self._turn_commands = turn_command_service
        # Tolerances granted by the destination-authority boundary during the
        # current launch (for example an authorized credential rotation).
        # Reset on every _validate_source_authority call; the launch embeds
        # them in its diagnostics artifact.
        self._destination_authority_notes: list[str] = []

    def _bound_session_factory(self) -> Any:
        return (
            async_sessionmaker(self._session.bind, expire_on_commit=False)
            if self._session.bind is not None
            else async_session_maker
        )

    @asynccontextmanager
    async def _artifact_service(
        self,
        existing: TemporalArtifactService | None = None,
    ) -> AsyncIterator[tuple[AsyncSession | None, TemporalArtifactService]]:
        if existing is not None or self._artifacts is not None:
            yield None, existing if existing is not None else self._artifacts
            return
        bound_factory = self._bound_session_factory()
        async with bound_factory() as artifact_session:
            yield artifact_session, get_checkpoint_branch_artifact_service(
                artifact_session
            )

    async def _read_ref(self, ref: str, *, field_name: str) -> bytes:
        if str(ref).startswith("artifact://omnigent/"):
            try:
                from moonmind.omnigent.bridge_artifacts import (
                    LocalOmnigentArtifactGateway,
                )

                return await LocalOmnigentArtifactGateway().read_bytes(str(ref))
            except Exception as exc:
                raise CheckpointBranchTurnLaunchError(
                    "authority_ref_unavailable", f"{field_name} is unavailable"
                ) from exc
        try:
            async with self._artifact_service() as (_session, artifacts):
                _artifact, payload = await artifacts.read(
                    artifact_id=_artifact_id(ref, field_name=field_name),
                    access=self._access,
                )
        except CheckpointBranchTurnLaunchError:
            raise
        except Exception as exc:
            raise CheckpointBranchTurnLaunchError(
                "authority_ref_unavailable", f"{field_name} is unavailable"
            ) from exc
        return payload

    async def _admit_restore_inputs(
        self,
        *,
        checkpoint: StepExecutionCheckpointModel,
        destination_workflow_id: str,
        namespace: str,
        artifact_service: TemporalArtifactService | None = None,
    ) -> None:
        """Delegate the source graph's verified restore closure, never payload refs.

        Called after source validation and canonical turn admission on fresh
        launches and redelivery. Local historical refs retain their existing
        guarded gateway; durable refs use the artifact owner's normal grants.
        """
        from moonmind.workflows.temporal.saved_work_dependencies import (
            verify_saved_work_dependencies,
        )

        source = checkpoint.omnigent
        if source is None:
            raise CheckpointBranchTurnLaunchError(
                "checkpoint_restore_unsupported", "checkpoint has no restore authority"
            )
        refs = [
            (source.external_state_ref, source.external_state_digest),
            (source.head_ref, source.head_digest),
            (source.workspace_checkpoint_ref, source.workspace_checkpoint_digest),
            *([(source.diff_ref, source.diff_digest)] if source.diff_ref else []),
            *((ref, None) for ref in (*source.instruction_refs, *source.context_refs)),
        ]
        async with self._artifact_service(artifact_service) as (_session, artifacts):
            admitted: set[str] = set()
            for ref, digest in dict.fromkeys(refs):
                if ref.startswith("artifact://omnigent/"):
                    continue
                artifact_id = _artifact_id(ref, field_name="checkpointRestoreInput")
                artifact, payload = await artifacts.read(
                    artifact_id=artifact_id, access=self._access
                )
                if digest is not None and _sha256(payload) != digest:
                    raise CheckpointBranchTurnLaunchError(
                        "checkpoint_digest_mismatch", "restore input bytes changed"
                    )
                admitted.add(artifact_id)
                closure = await verify_saved_work_dependencies(
                    artifacts, artifact=artifact, payload=payload, access=self._access
                )
                if closure is not None:
                    admitted.update(entry.artifact_id for entry in closure.dependencies)
            # Preflight the entire closure before installing any read grants.
            await artifacts.delegate_read_access(
                artifact_ids=admitted,
                workflow_id=destination_workflow_id,
                namespace=namespace,
                access=self._access,
            )

    async def _validated_remediation_context_ref(
        self, turn: WorkflowCheckpointBranchTurn
    ) -> str | None:
        """Resolve the turn-owned remediation input before launch artifacts exist."""

        ref = str((turn.diagnostics or {}).get("remediationContextRef") or "").strip()
        if not ref:
            return None
        record = (
            await self._session.execute(
                select(WorkflowCheckpointBranchArtifact).where(
                    WorkflowCheckpointBranchArtifact.branch_id == turn.branch_id,
                    WorkflowCheckpointBranchArtifact.branch_turn_id
                    == turn.branch_turn_id,
                    WorkflowCheckpointBranchArtifact.artifact_kind
                    == "input.branch_turn.remediation_context.json",
                )
            )
        ).scalar_one_or_none()
        if record is None or record.artifact_ref != ref:
            raise CheckpointBranchTurnLaunchError(
                "remediation_context_authority_changed",
                "stored remediation context authority changed",
            )
        await self._read_ref(ref, field_name="remediationContextRef")
        return ref

    async def _write_artifact(
        self, *, content_type: str, payload: bytes, kind: str, branch_turn_id: str
    ) -> str:
        digest = _sha256(payload).removeprefix("sha256:")
        async with self._artifact_service() as (artifact_session, artifacts):
            artifact: TemporalArtifact | None = None
            if artifact_session is not None:
                # Artifact creation commits independently from the launch
                # claim.  Resolve an earlier owned artifact first so a crash
                # after blob persistence but before claim persistence reuses
                # the exact immutable ref.
                artifact = (
                    await artifact_session.execute(
                        select(TemporalArtifact)
                        .where(
                            TemporalArtifact.created_by_principal
                            == self._principal,
                            TemporalArtifact.metadata_json["kind"].as_string()
                            == kind,
                            TemporalArtifact.metadata_json[
                                "branchTurnId"
                            ].as_string()
                            == branch_turn_id,
                        )
                        .order_by(
                            TemporalArtifact.created_at,
                            TemporalArtifact.artifact_id,
                        )
                        .limit(1)
                    )
                ).scalar_one_or_none()
            if artifact is not None:
                metadata_matches = (
                    artifact.sha256 in {None, digest}
                    and artifact.size_bytes in {None, len(payload)}
                    and artifact.content_type in {None, content_type}
                )
                if not metadata_matches:
                    if getattr(artifact.status, "value", artifact.status) != (
                        "complete"
                    ):
                        raise CheckpointBranchTurnLaunchError(
                            "launch_artifact_conflict",
                            f"owned branch-turn artifact {kind} changed across retry",
                        )
                    _stored, existing_payload = await artifacts.read(
                        artifact_id=artifact.artifact_id,
                        access=self._access,
                    )
                    if not _launch_retry_payloads_equivalent(
                        existing_payload, payload
                    ):
                        raise CheckpointBranchTurnLaunchError(
                            "launch_artifact_conflict",
                            f"owned branch-turn artifact {kind} changed across retry",
                        )
                    # Retain the historical serialization for already-owned
                    # artifacts: the retry carries the same grant under the
                    # current spelling, so reattach without rewriting history.
                    return f"artifact://{artifact.artifact_id}"
                if getattr(artifact.status, "value", artifact.status) == "complete":
                    _stored, existing_payload = await artifacts.read(
                        artifact_id=artifact.artifact_id,
                        access=self._access,
                    )
                    if existing_payload != payload:
                        raise CheckpointBranchTurnLaunchError(
                            "launch_artifact_conflict",
                            f"owned branch-turn artifact {kind} changed across retry",
                        )
                    return f"artifact://{artifact.artifact_id}"
            else:
                artifact, _upload = await artifacts.create(
                    principal=self._principal,
                    content_type=content_type,
                    size_bytes=len(payload),
                    sha256=digest,
                    retention_class=TemporalArtifactRetentionClass.LONG,
                    link=self._artifact_link,
                    metadata_json={
                        "kind": kind,
                        "branchTurnId": branch_turn_id,
                        "issue": "MoonLadderStudios/MoonMind#3621",
                    },
                )
            await artifacts.write_complete(
                artifact_id=artifact.artifact_id,
                principal=self._principal,
                payload=payload,
                content_type=content_type,
            )
            return f"artifact://{artifact.artifact_id}"

    async def persist_instruction_text(
        self, *, text: str, branch_turn_id: str
    ) -> tuple[str, str]:
        """Persist authored text as immutable input instead of an inline URI."""

        payload = text.encode("utf-8")
        ref = await self._write_artifact(
            content_type="text/markdown",
            payload=payload,
            kind="input.branch_turn.instructions.md",
            branch_turn_id=branch_turn_id,
        )
        return ref, _sha256(payload)

    async def _load_graph_authority(
        self, *, workflow_id: str, branch_id: str, branch_turn_id: str
    ) -> tuple[
        WorkflowCheckpointBranch,
        WorkflowCheckpointBranchTurn,
        WorkflowCheckpointBranchGitBinding,
        TemporalExecutionCanonicalRecord,
    ]:
        branch = (
            await self._session.execute(
                select(WorkflowCheckpointBranch)
                .where(WorkflowCheckpointBranch.branch_id == branch_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if branch is None or branch.workflow_id != workflow_id:
            raise CheckpointBranchTurnLaunchError(
                "branch_not_found", "checkpoint branch was not found"
            )
        turn = (
            await self._session.execute(
                select(WorkflowCheckpointBranchTurn)
                .where(
                    WorkflowCheckpointBranchTurn.branch_turn_id == branch_turn_id
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if turn is None or turn.branch_id != branch_id:
            raise CheckpointBranchTurnLaunchError(
                "branch_turn_not_found", "checkpoint branch turn was not found"
            )
        binding = await self._session.get(WorkflowCheckpointBranchGitBinding, branch_id)
        if binding is None:
            raise CheckpointBranchTurnLaunchError(
                "git_binding_missing", "isolated git binding is missing"
            )
        source = await self._session.get(
            TemporalExecutionCanonicalRecord, workflow_id, populate_existing=True
        )
        if source is None:
            raise CheckpointBranchTurnLaunchError(
                "source_execution_missing", "source workflow is missing"
            )
        return branch, turn, binding, source

    async def _validate_source_authority(
        self,
        *,
        branch: WorkflowCheckpointBranch,
        turn: WorkflowCheckpointBranchTurn,
        binding: WorkflowCheckpointBranchGitBinding,
        source: TemporalExecutionCanonicalRecord,
        expected_head_version: int | None,
    ) -> tuple[
        StepExecutionCheckpointModel,
        ManagedAgentProviderProfile,
        dict[str, Any],
    ]:
        """Validate saved source content before live destination authority."""

        self._destination_authority_notes = []
        checkpoint, follow_up_retrieval = await self._validate_source_content(
            branch=branch,
            turn=turn,
            binding=binding,
            source=source,
            expected_head_version=expected_head_version,
        )
        profile, policy_snapshot = await self._validate_destination_authority(
            branch=branch,
            turn=turn,
            binding=binding,
            checkpoint=checkpoint,
            follow_up_retrieval=follow_up_retrieval,
        )
        return checkpoint, profile, policy_snapshot

    async def _validate_source_content(
        self,
        *,
        branch: WorkflowCheckpointBranch,
        turn: WorkflowCheckpointBranchTurn,
        binding: WorkflowCheckpointBranchGitBinding,
        source: TemporalExecutionCanonicalRecord,
        expected_head_version: int | None,
    ) -> tuple[StepExecutionCheckpointModel, dict[str, Any] | None]:
        """Reject changed saved content before any live authority is consulted.

        Only immutable persisted inputs are compared here: the source
        workflow/run/step/boundary pinning, artifact digests, the exact
        predecessor output, the instruction digest, and the stored runtime
        selection against the saved checkpoint. Saved content is not a live
        session, credential lease, or permission, so nothing here consults
        current provider, host, or policy state.
        """

        parent_turn_id = turn.parent_turn_id or branch.parent_turn_id
        if parent_turn_id is None and source.run_id != branch.source_run_id:
            raise CheckpointBranchTurnLaunchError(
                "source_run_stale", "pinned source run no longer matches"
            )
        if branch.root_workflow_id != branch.workflow_id:
            raise CheckpointBranchTurnLaunchError(
                "root_workflow_mismatch", "stored root Workflow authority changed"
            )
        if expected_head_version is not None and (
            branch.current_head_version != expected_head_version
        ):
            raise CheckpointBranchTurnLaunchError(
                "branch_head_stale", "expected branch head version does not match"
            )
        # A successfully launched turn advances ``current_head_checkpoint_ref``
        # to its output checkpoint.  Exact idempotent delivery must reattach to
        # that already-owned turn, not reinterpret its immutable source as a
        # fresh claim against the now-advanced branch head.  Unlaunched turns
        # still require the current head to match before any side effect.
        if (
            not turn.created_step_execution_id
            and branch.current_head_checkpoint_ref != turn.source_checkpoint_ref
        ):
            raise CheckpointBranchTurnLaunchError(
                "branch_head_checkpoint_changed",
                "turn source no longer matches the persisted branch head",
            )
        if branch.workspace_policy != turn.workspace_policy:
            raise CheckpointBranchTurnLaunchError(
                "workspace_policy_changed", "stored workspace policy changed"
            )
        if branch.runtime_context_policy != turn.runtime_context_policy:
            raise CheckpointBranchTurnLaunchError(
                "runtime_context_policy_changed",
                "stored runtime-context policy changed",
            )
        if turn.runtime_context_policy != "fresh_agent_run":
            raise CheckpointBranchTurnLaunchError(
                "runtime_context_policy_unsupported",
                "Checkpoint Branch turns require fresh_agent_run",
            )
        if binding.work_branch in {"", "HEAD", "main", "master"}:
            raise CheckpointBranchTurnLaunchError(
                "git_binding_not_isolated", "git work branch is not isolated"
            )
        if (
            branch.git_repository != binding.repository
            or branch.git_base_branch != binding.base_branch
            or branch.git_base_commit != binding.base_commit
            or branch.git_work_branch != binding.work_branch
        ):
            raise CheckpointBranchTurnLaunchError(
                "git_binding_changed", "stored git binding authority changed"
            )

        branch_state_authority = (
            branch.source_state_kind,
            branch.source_state_ref,
            branch.source_state_digest,
        )
        turn_state_authority = (
            turn.source_state_kind,
            turn.source_state_ref,
            turn.source_state_digest,
        )
        if branch_state_authority != turn_state_authority:
            raise CheckpointBranchTurnLaunchError(
                "source_state_authority_changed",
                "stored source-state authority changed",
            )
        if any(turn_state_authority):
            if not turn.source_state_kind or not turn.source_state_ref:
                raise CheckpointBranchTurnLaunchError(
                    "source_state_authority_invalid",
                    "stored source-state authority is incomplete",
                )
            source_state_bytes = await self._read_ref(
                turn.source_state_ref, field_name="sourceStateRef"
            )
            if (
                turn.source_state_digest
                and _sha256(source_state_bytes) != turn.source_state_digest
            ):
                raise CheckpointBranchTurnLaunchError(
                    "source_state_digest_mismatch",
                    "stored source-state authority changed",
                )

        checkpoint_bytes = await self._read_ref(
            turn.source_checkpoint_ref, field_name="sourceCheckpointRef"
        )
        actual_checkpoint_digest = _sha256(checkpoint_bytes)
        for expected in (
            turn.source_checkpoint_digest,
            branch.source_checkpoint_digest
            if turn.source_checkpoint_ref == branch.source_checkpoint_ref
            else None,
        ):
            if expected and expected != actual_checkpoint_digest:
                raise CheckpointBranchTurnLaunchError(
                    "checkpoint_digest_mismatch", "source checkpoint digest changed"
                )
        try:
            checkpoint = StepExecutionCheckpointModel.model_validate_json(
                checkpoint_bytes
            )
        except Exception as exc:
            raise CheckpointBranchTurnLaunchError(
                "checkpoint_schema_invalid", "source checkpoint schema is invalid"
            ) from exc
        if checkpoint.omnigent is None:
            raise CheckpointBranchTurnLaunchError(
                "checkpoint_restore_unsupported",
                "source checkpoint has no Omnigent cold-restore authority",
            )
        if checkpoint.validation is not None and not checkpoint.validation.valid:
            raise CheckpointBranchTurnLaunchError(
                "checkpoint_validation_failed", "source checkpoint is not valid"
            )
        source_identity = checkpoint.source
        if (
            checkpoint.omnigent.workflow_id,
            checkpoint.omnigent.run_id,
            checkpoint.omnigent.logical_step_id,
            checkpoint.omnigent.boundary,
        ) != (
            source_identity.workflow_id,
            source_identity.run_id,
            source_identity.logical_step_id,
            checkpoint.boundary,
        ):
            raise CheckpointBranchTurnLaunchError(
                "checkpoint_semantic_identity_mismatch",
                "source checkpoint semantic identity changed",
            )
        if checkpoint.boundary != branch.source_checkpoint_boundary:
            raise CheckpointBranchTurnLaunchError(
                "checkpoint_boundary_mismatch",
                "source checkpoint boundary changed",
            )
        if parent_turn_id:
            parent_turn = await self._session.get(
                WorkflowCheckpointBranchTurn, parent_turn_id
            )
            if parent_turn is None or not parent_turn.created_step_execution_id:
                raise CheckpointBranchTurnLaunchError(
                    "parent_turn_authority_missing",
                    "parent turn has no server-owned Step Execution authority",
                )
            expected_parent_branch_id = (
                branch.parent_branch_id
                if branch.parent_branch_id
                and branch.parent_turn_id
                and parent_turn_id == branch.parent_turn_id
                else branch.branch_id
            )
            if parent_turn.branch_id != expected_parent_branch_id:
                raise CheckpointBranchTurnLaunchError(
                    "parent_turn_branch_mismatch",
                    "parent turn does not belong to the persisted parent branch",
                )
            parent_checkpoint = (
                await self._session.execute(
                    select(WorkflowCheckpointBranchArtifact).where(
                        WorkflowCheckpointBranchArtifact.branch_id
                        == parent_turn.branch_id,
                        WorkflowCheckpointBranchArtifact.branch_turn_id
                        == parent_turn.branch_turn_id,
                        WorkflowCheckpointBranchArtifact.artifact_kind
                        == "output.branch_turn.checkpoint.json",
                    )
                )
            ).scalar_one_or_none()
            if (
                parent_checkpoint is None
                or parent_checkpoint.artifact_ref != turn.source_checkpoint_ref
            ):
                raise CheckpointBranchTurnLaunchError(
                    "parent_turn_checkpoint_mismatch",
                    "turn source is not the persisted parent output checkpoint",
                )
            if (
                parent_checkpoint.digest
                and parent_checkpoint.digest != actual_checkpoint_digest
            ):
                raise CheckpointBranchTurnLaunchError(
                    "parent_turn_checkpoint_digest_mismatch",
                    "parent output checkpoint digest changed",
                )
            if checkpoint.omnigent.step_execution_id != (
                parent_turn.created_step_execution_id
            ):
                raise CheckpointBranchTurnLaunchError(
                    "parent_turn_execution_mismatch",
                    "parent checkpoint Step Execution identity changed",
                )
        else:
            expected_identity = (
                branch.workflow_id,
                branch.source_run_id,
                branch.logical_step_id,
                branch.source_execution_ordinal,
                branch.source_checkpoint_boundary,
            )
            actual_identity = (
                source_identity.workflow_id,
                source_identity.run_id,
                source_identity.logical_step_id,
                source_identity.execution_ordinal,
                checkpoint.boundary,
            )
            if actual_identity != expected_identity:
                raise CheckpointBranchTurnLaunchError(
                    "checkpoint_lineage_mismatch", "source checkpoint lineage changed"
                )

        instruction_bytes = await self._read_ref(
            turn.instruction_ref, field_name="instructionRef"
        )
        if _sha256(instruction_bytes) != turn.instruction_digest:
            raise CheckpointBranchTurnLaunchError(
                "instruction_digest_mismatch", "branch instructions changed"
            )

        follow_up_retrieval_value = (turn.diagnostics or {}).get(
            "followUpRetrieval"
        )
        if follow_up_retrieval_value is not None and not isinstance(
            follow_up_retrieval_value, Mapping
        ):
            raise CheckpointBranchTurnLaunchError(
                "retrieval_authority_invalid",
                "stored follow-up retrieval authority is invalid",
            )
        follow_up_retrieval = _canonical_follow_up_retrieval(
            follow_up_retrieval_value
        )
        if follow_up_retrieval is not None:
            try:
                AgentExecutionRequest(
                    agentKind="external",
                    agentId="omnigent",
                    correlationId=turn.branch_turn_id,
                    idempotencyKey=f"checkpoint-branch-retrieval:{turn.branch_turn_id}",
                    parameters={"followUpRetrieval": follow_up_retrieval},
                )
            except Exception as exc:
                raise CheckpointBranchTurnLaunchError(
                    "retrieval_authority_invalid",
                    "stored follow-up retrieval authority is invalid",
                ) from exc

        omnigent = checkpoint.omnigent
        selection = dict((branch.diagnostics or {}).get("runtimeSelection") or {})
        selected_runtime_policy = str(
            selection.get("runtimeContextPolicy") or ""
        ).strip()
        if selected_runtime_policy and selected_runtime_policy != (
            turn.runtime_context_policy
        ):
            raise CheckpointBranchTurnLaunchError(
                "runtime_selection_policy_mismatch",
                "runtime selection differs from the stored turn policy",
            )
        selected_work_branch = str(selection.get("gitWorkBranch") or "").strip()
        if selected_work_branch and selected_work_branch != binding.work_branch:
            raise CheckpointBranchTurnLaunchError(
                "runtime_selection_branch_mismatch",
                "runtime selection differs from the isolated git binding",
            )
        for field_name in ("model", "effort"):
            selected_value = selection.get(field_name)
            if selected_value is not None and (
                not isinstance(selected_value, str) or not selected_value.strip()
            ):
                raise CheckpointBranchTurnLaunchError(
                    f"{field_name}_selection_invalid",
                    f"stored {field_name} selection is invalid",
                )
        try:
            compile_branch_publish_mode(selection.get("publishMode"))
        except BranchPublishModeError as exc:
            raise CheckpointBranchTurnLaunchError(
                "publish_intent_unsupported", "stored publish intent is unsupported"
            ) from exc
        selected_launch_policy = str(
            selection.get("launchPolicyRef") or ""
        ).strip()
        if (
            selected_launch_policy
            and selected_launch_policy != omnigent.launch_policy_ref
        ):
            raise CheckpointBranchTurnLaunchError(
                "launch_policy_mismatch",
                "stored launch policy differs from checkpoint authority",
            )
        selected_profile = str(selection.get("providerProfileRef") or "").strip()
        if selected_profile and selected_profile != omnigent.provider_profile_id:
            raise CheckpointBranchTurnLaunchError(
                "provider_profile_mismatch",
                "stored Provider Profile differs from checkpoint authority",
            )
        selected_execution_profile = str(
            selection.get("executionProfileRef") or ""
        ).strip()
        if (
            selected_execution_profile
            and selected_execution_profile != omnigent.execution_profile_ref
        ):
            raise CheckpointBranchTurnLaunchError(
                "execution_profile_mismatch",
                "stored execution profile differs from checkpoint authority",
            )
        selected_plan_ref = str(selection.get("executionPlanRef") or "").strip()
        checkpoint_plan_ref = str(
            omnigent.execution_plan_ref or ""
        ).strip()
        if selected_plan_ref and selected_plan_ref != checkpoint_plan_ref:
            raise CheckpointBranchTurnLaunchError(
                "execution_plan_mismatch",
                "stored execution plan differs from checkpoint authority",
            )
        agent_snapshot = selection.get("agentProfileSnapshot")
        agent_identity = selection.get("agentProfile")
        if agent_snapshot is not None:
            if not isinstance(agent_snapshot, Mapping) or not isinstance(
                agent_identity, Mapping
            ):
                raise CheckpointBranchTurnLaunchError(
                    "agent_profile_snapshot_invalid",
                    "stored Agent Profile snapshot identity is incomplete",
                )
            for key in ("profileId", "version", "digest"):
                if agent_identity.get(key) != agent_snapshot.get(key):
                    raise CheckpointBranchTurnLaunchError(
                        "agent_profile_snapshot_changed",
                        "stored Agent Profile snapshot identity changed",
                    )
            snapshot_provider = str(
                agent_snapshot.get("providerProfileRef") or ""
            ).strip()
            if snapshot_provider and snapshot_provider != omnigent.provider_profile_id:
                raise CheckpointBranchTurnLaunchError(
                    "agent_profile_provider_mismatch",
                    "Agent Profile snapshot Provider Profile changed",
                )
            usage = (
                await self._session.execute(
                    select(OmnigentAgentProfileUsage).where(
                        OmnigentAgentProfileUsage.consumer_type == "checkpoint",
                        OmnigentAgentProfileUsage.consumer_id == branch.branch_id,
                    )
                )
            ).scalar_one_or_none()
            if usage is None or usage.effective_snapshot != dict(agent_snapshot):
                raise CheckpointBranchTurnLaunchError(
                    "agent_profile_snapshot_unavailable",
                    "immutable Agent Profile snapshot authority is unavailable",
                )
        return checkpoint, follow_up_retrieval

    async def _validate_destination_authority(
        self,
        *,
        branch: WorkflowCheckpointBranch,
        turn: WorkflowCheckpointBranchTurn,
        binding: WorkflowCheckpointBranchGitBinding,
        checkpoint: StepExecutionCheckpointModel,
        follow_up_retrieval: dict[str, Any] | None,
    ) -> tuple[ManagedAgentProviderProfile, dict[str, Any]]:
        """Admit the fresh branch against current destination authority.

        Runs after _validate_source_content. The separately authorized fresh
        branch uses ordinary destination admission: the live Provider Profile
        row, the current runtime/policy resolver, and the actual supported
        restore/capability path. Rotation of a still-authorized Profile does
        not by itself invalidate saved content, but current revocation or
        incompatible live-session authority still rejects. Old credentials
        are never restored from the checkpoint: the launch manifest already
        carries runtimeSessionReset with no source session or OAuth lease
        reuse.
        """

        omnigent = checkpoint.omnigent
        assert omnigent is not None
        source_identity = checkpoint.source
        selection = dict((branch.diagnostics or {}).get("runtimeSelection") or {})
        profile = await load_own_profile(self._session, omnigent.provider_profile_id)
        if profile is None:
            raise CheckpointBranchTurnLaunchError(
                "provider_profile_missing", "Provider Profile is missing"
            )
        auth_state = getattr(profile.auth_state, "value", profile.auth_state)
        if (
            not profile.enabled
            or auth_state != ProviderProfileAuthState.CONNECTED.value
        ):
            raise CheckpointBranchTurnLaunchError(
                "provider_profile_not_ready", "Provider Profile is not launch ready"
            )
        # Credential generation drift is not rejected here. Readiness above
        # already established the live Profile is still authorized, so a
        # rotation alone does not invalidate saved content. The drift is
        # tolerated below only when the actual restore/capability path is
        # otherwise fully valid; current revocation (rejected above) or any
        # other incompatible live-session authority still rejects.
        selected_runtime = str(selection.get("runtimeId") or "").strip()
        current_runtime = str(
            getattr(profile.runtime_id, "value", profile.runtime_id)
        ).strip()
        if selected_runtime and selected_runtime != current_runtime:
            raise CheckpointBranchTurnLaunchError(
                "runtime_selection_mismatch",
                "stored runtime selection differs from the Provider Profile",
            )
        if binding.base_commit != omnigent.baseline_commit:
            raise CheckpointBranchTurnLaunchError(
                "repository_baseline_mismatch",
                "git base commit differs from checkpoint baseline",
            )

        try:
            policy_snapshot = await OmnigentPolicyService(
                self._session
            ).resolve_runtime_snapshot(omnigent.launch_policy_ref)
        except Exception as exc:
            raise CheckpointBranchTurnLaunchError(
                "policy_authority_unavailable", "launch policy authority is unavailable"
            ) from exc
        if follow_up_retrieval is not None:
            try:
                compiled_retrieval = compile_follow_up_retrieval_policy()
                enforce_required_follow_up_retrieval(
                    follow_up_retrieval,
                    compiled_retrieval,
                )
            except Exception as exc:
                raise CheckpointBranchTurnLaunchError(
                    "retrieval_authority_incompatible",
                    "stored follow-up retrieval authority is incompatible with "
                    "the current launch policy",
                ) from exc

        referenced: dict[str, bytes] = {}
        refs = [
            omnigent.external_state_ref,
            omnigent.head_ref,
            omnigent.workspace_checkpoint_ref,
            omnigent.diff_ref,
            omnigent.resource_manifest_ref,
            omnigent.capture_manifest_ref,
            *omnigent.instruction_refs,
            *omnigent.context_refs,
        ]
        for ref in dict.fromkeys(item for item in refs if item):
            referenced[str(ref)] = await self._read_ref(
                str(ref), field_name="checkpointAuthorityRef"
            )
        validation = validate_restore_material(
            omnigent,
            workflow_id=source_identity.workflow_id,
            run_id=source_identity.run_id,
            logical_step_id=source_identity.logical_step_id,
            step_execution_id=omnigent.step_execution_id,
            attempt_ordinal=omnigent.attempt_ordinal,
            boundary=omnigent.boundary,
            provider_profile_id=profile.profile_id,
            credential_generation=profile.credential_generation,
            repository_baseline=binding.base_commit or "",
            repository_head=omnigent.head_commit,
            artifact_reader=lambda ref: referenced[ref],
            policy_snapshot=policy_snapshot,
        )
        if not validation.valid or not validation.branch_creation_available:
            if validation.reasons == ["credential_generation_mismatch"]:
                # The live Profile above is still authorized (enabled and
                # connected), so this sole drift is an authorized credential
                # rotation, not revoked or incompatible authority. Tolerate
                # it and record the grant for launch diagnostics. Any
                # additional reason still rejects below.
                self._destination_authority_notes.append(
                    "credential_generation_rotated"
                )
                # Carry the live generation into the restore contract: the
                # launch embeds this checkpoint copy in the AgentRun request,
                # and the downstream branch_from_checkpoint boundary compares
                # its generation with the then-current one. Leaving the stale
                # value would fail one boundary later.
                omnigent.credential_generation = profile.credential_generation
                validation = validation.model_copy(
                    update={
                        "valid": True,
                        "workspace_cold_restore_available": True,
                        "branch_creation_available": True,
                    }
                )
            else:
                reason = validation.reasons[0] if validation.reasons else "unknown"
                raise CheckpointBranchTurnLaunchError(
                    "checkpoint_restore_validation_failed",
                    f"checkpoint branch restore is unavailable: {reason}",
                )
        try:
            materialize_cold_restore_inputs(omnigent, validation)
        except ValueError as exc:
            raise CheckpointBranchTurnLaunchError(
                "checkpoint_restore_validation_failed",
                f"checkpoint branch restore is unavailable: {exc}",
            ) from exc
        return profile, policy_snapshot

    async def launch(
        self,
        *,
        workflow_id: str,
        branch_id: str,
        branch_turn_id: str,
        intent: CheckpointBranchTurnLaunchRequest | Mapping[str, Any],
    ) -> WorkflowCheckpointBranchTurn:
        """Claim and start the durable owner; duplicates reuse exact identity."""

        request = (
            intent
            if isinstance(intent, CheckpointBranchTurnLaunchRequest)
            else CheckpointBranchTurnLaunchRequest.model_validate(intent)
        )
        branch, turn, binding, source = await self._load_graph_authority(
            workflow_id=workflow_id,
            branch_id=branch_id,
            branch_turn_id=branch_turn_id,
        )
        _reject_unreviewed_assessment_branch(source)
        self._artifact_link = {
            "namespace": source.namespace,
            "workflow_id": source.workflow_id,
            "run_id": source.run_id,
            "link_type": "checkpoint_branch.turn",
            "label": f"Checkpoint Branch turn {branch_turn_id}",
        }
        launch_key = build_branch_turn_launch_idempotency_key(
            workflow_id=workflow_id,
            branch_id=branch_id,
            branch_turn_id=branch_turn_id,
        )
        checkpoint, profile, policy_snapshot = await self._validate_source_authority(
            branch=branch,
            turn=turn,
            binding=binding,
            source=source,
            expected_head_version=request.expected_branch_head_version,
        )
        from moonmind.omnigent.control_plane.repositories import (
            ControlPlaneRepositories,
            OmnigentControlPlaneStore,
        )
        from moonmind.omnigent.control_plane.turn_commands import (
            CanonicalSessionBootstrap,
            CanonicalTurnCommandService,
        )
        from moonmind.omnigent.control_plane.turn_sources import TurnSource

        source_command = self._turn_commands or CanonicalTurnCommandService(
            OmnigentControlPlaneStore(self._bound_session_factory())
        )

        canonical_claim = await source_command.claim_with_repositories(
            ControlPlaneRepositories.bind(self._session),
            workflow_id=checkpoint.omnigent.workflow_id,
            provider_session_ref=str(
                checkpoint.omnigent.omnigent_session_id or ""
            ),
            chat_binding_id=None,
            command_type="checkpoint_branch_resume",
            turn_source=TurnSource.CHECKPOINT_RESUME,
            idempotency_key=turn.idempotency_key,
            payload_digest=turn.instruction_digest,
            step_execution_id=checkpoint.omnigent.step_execution_id,
            bootstrap=CanonicalSessionBootstrap(
                provider="omnigent",
                step_execution_id=checkpoint.omnigent.step_execution_id,
                agent_run_id=checkpoint.omnigent.bridge_session_id,
                source_idempotency_key=checkpoint.omnigent.idempotency_key,
                execution_plan_ref=checkpoint.omnigent.execution_plan_ref,
            ),
        )
        from moonmind.omnigent.control_plane.records import ControlPlaneOutcome

        if canonical_claim.outcome not in {
            ControlPlaneOutcome.APPLIED,
            ControlPlaneOutcome.ALREADY_APPLIED,
        }:
            raise CheckpointBranchTurnLaunchError(
                "canonical_turn_command_not_owned",
                "checkpoint branch command is owned by another delivery",
            )
        if (
            canonical_claim.outcome is ControlPlaneOutcome.ALREADY_APPLIED
            and not turn.created_step_execution_id
        ):
            raise CheckpointBranchTurnLaunchError(
                "canonical_turn_reconciliation_required",
                "the canonical checkpoint command is settled without matching "
                "branch execution authority",
            )
        # The canonical command is the authority for every later artifact,
        # workflow start, and provider-facing turn. Make it durable before any
        # such side effect, including replay reattachment.
        await self._session.commit()
        if turn.created_step_execution_id:
            await self._start_claimed_turn(
                branch=branch, turn=turn, binding=binding, checkpoint=checkpoint
            )
            if canonical_claim.outcome is ControlPlaneOutcome.APPLIED:
                await source_command.settle(
                    workflow_id=checkpoint.omnigent.workflow_id,
                    idempotency_key=turn.idempotency_key,
                    outcome=ControlPlaneOutcome.APPLIED,
                    result_ref=str(turn.step_execution_manifest_ref or "") or None,
                )
            return turn
        count = int(
            (
                await self._session.execute(
                    select(func.count())
                    .select_from(WorkflowCheckpointBranchTurn)
                    .where(
                        WorkflowCheckpointBranchTurn.branch_id == branch_id,
                        WorkflowCheckpointBranchTurn.created_at <= turn.created_at,
                    )
                )
            ).scalar_one()
        )
        logical_step_id = branch.logical_step_id or "checkpoint-branch"
        identity = build_branch_turn_execution_identity(
            branch_id=branch_id,
            branch_turn_id=branch_turn_id,
            logical_step_id=logical_step_id,
            ordinal=max(count, 1),
        )
        locator_id = hashlib.sha256(
            f"{identity.workflow_id}:{identity.step_execution_id}".encode()
        ).hexdigest()[:24]
        runtime_selection = dict(
            (branch.diagnostics or {}).get("runtimeSelection") or {}
        )
        agent_snapshot = runtime_selection.get("agentProfileSnapshot")
        if agent_snapshot is not None:
            try:
                runtime_selection = compile_agent_profile_snapshot_parameters(
                    runtime_selection,
                    snapshot=agent_snapshot,
                )
            except (TypeError, ValueError) as exc:
                raise CheckpointBranchTurnLaunchError(
                    "agent_profile_snapshot_invalid",
                    "stored Agent Profile snapshot cannot be compiled",
                ) from exc
        budget_value = (turn.diagnostics or {}).get(
            "maxBudgetUsd",
            runtime_selection.get("maxBudgetUsd"),
        )
        if budget_value is not None:
            if (
                isinstance(budget_value, bool)
                or not isinstance(budget_value, (int, float))
                or not math.isfinite(float(budget_value))
                or float(budget_value) <= 0
            ):
                raise CheckpointBranchTurnLaunchError(
                    "max_budget_invalid",
                    "stored maximum budget must be a finite positive number",
                )
            runtime_selection["maxBudgetUsd"] = float(budget_value)
        follow_up_retrieval = _canonical_follow_up_retrieval(
            (turn.diagnostics or {}).get("followUpRetrieval")
        )
        model = runtime_selection.get("model") or profile.default_model
        effort = runtime_selection.get("effort") or profile.default_effort
        try:
            publish_mode = compile_branch_publish_mode(
                runtime_selection.get("publishMode")
            )
        except BranchPublishModeError as exc:
            raise CheckpointBranchTurnLaunchError(
                "publish_intent_unsupported", "stored publish intent is unsupported"
            ) from exc
        # The branch-canonical spelling stays in runtime selection, manifests,
        # and API projections. The AgentExecutionRequest parameters carry the
        # destination spelling the shared workspace publisher acts on, so an
        # authorized pull_request intent is not silently skipped downstream.
        destination_publish_mode = branch_publish_mode_for_destination(publish_mode)
        repository_branch = binding.work_branch
        runtime_selection = {
            **runtime_selection,
            "providerProfileRef": profile.profile_id,
            "executionProfileRef": checkpoint.omnigent.execution_profile_ref,
            "runtimeId": str(
                getattr(profile.runtime_id, "value", profile.runtime_id)
            ),
            "launchPolicyRef": checkpoint.omnigent.launch_policy_ref,
            "model": model,
            "effort": effort,
            "runtimeContextPolicy": turn.runtime_context_policy,
            "publishMode": publish_mode,
            "gitWorkBranch": binding.work_branch,
        }
        # A checkpoint continuation consumes the source session's immutable
        # plan. It must not re-resolve harness, model, Provider Profile, Host
        # Class, launch policy, repository, workspace, or Skill authority.
        # Checkpoints created before plan admission carry no plan, and no
        # replacement is synthesized: their turn fails closed as unrealizable.
        source_plan_ref = str(
            checkpoint.omnigent.execution_plan_ref or ""
        ).strip()
        if source_plan_ref:
            runtime_selection["executionPlanRef"] = source_plan_ref
        remediation_context_ref = await self._validated_remediation_context_ref(turn)
        branch.diagnostics = {
            **(branch.diagnostics or {}),
            "runtimeSelection": runtime_selection,
        }
        source_immutable = {
            "instructionDigest": f"source:{checkpoint.omnigent.idempotency_key}",
            "runtimeId": str(getattr(profile.runtime_id, "value", profile.runtime_id)),
            "model": model,
            "effort": effort,
            "providerProfileId": profile.profile_id,
            "launchPolicyRef": checkpoint.omnigent.launch_policy_ref,
            "repositoryBranch": checkpoint.omnigent.source_branch,
            "publishMode": checkpoint.omnigent.publication_state,
        }
        requested_immutable = {
            **source_immutable,
            "instructionDigest": turn.instruction_digest,
            "repositoryBranch": repository_branch,
            "publishMode": publish_mode,
            **(
                {"maxBudgetUsd": runtime_selection["maxBudgetUsd"]}
                if "maxBudgetUsd" in runtime_selection
                else {}
            ),
        }
        context = {
            "schemaVersion": "checkpoint-branch-context/v1",
            "workflowId": workflow_id,
            "branchId": branch_id,
            "branchTurnId": branch_turn_id,
            "sourceCheckpointRef": turn.source_checkpoint_ref,
            "instructionRef": turn.instruction_ref,
            "instructionDigest": turn.instruction_digest,
            "runtimeSelection": runtime_selection,
            "followUpRetrieval": follow_up_retrieval,
            **(
                {"remediationContextRef": remediation_context_ref}
                if remediation_context_ref is not None
                else {}
            ),
            "gitBinding": {
                "repository": binding.repository,
                "baseBranch": binding.base_branch,
                "baseCommit": binding.base_commit,
                "workBranch": binding.work_branch,
            },
        }
        context_bytes = json.dumps(
            context, sort_keys=True, separators=(",", ":")
        ).encode()
        context_ref = await self._write_artifact(
            content_type="application/vnd.moonmind.checkpoint-branch-context+json",
            payload=context_bytes,
            kind="runtime.branch_turn.context_bundle.json",
            branch_turn_id=branch_turn_id,
        )
        # The complete immutable configuration stays in the verified branch
        # usage and context artifact. AgentRun carries only selection metadata;
        # providerRequirements and arbitrary configuration sections are not a
        # compact runtime contract (and can contain credential metadata keys).
        compact_runtime_selection = {
            key: runtime_selection[key]
            for key in (
                "providerProfileRef", "executionProfileRef", "profileId",
                "agentProfile", "runtimeId", "model", "effort", "maxBudgetUsd",
                "runtimeContextPolicy", "publishMode", "gitWorkBranch",
                "launchPolicyRef", "executionPlanRef",
            )
            if key in runtime_selection
        }
        step_launch = {
            "schemaVersion": "v1",
            "workflowId": identity.workflow_id,
            "runId": identity.semantic_run_id,
            "logicalStepId": identity.logical_step_id,
            "executionOrdinal": identity.execution_ordinal,
            "stepExecutionId": identity.step_execution_id,
            "reason": "checkpoint_branch",
            "runtimeContextPolicy": "fresh_agent_run",
            "contextBundleRef": context_ref,
            "contextBundleDigest": _sha256(context_bytes),
            "preparedInputRefs": list(
                dict.fromkeys(
                    [
                        turn.instruction_ref,
                        turn.source_checkpoint_ref,
                        *(
                            [remediation_context_ref]
                            if remediation_context_ref is not None
                            else []
                        ),
                    ]
                )
            ),
            "runtimeSelection": compact_runtime_selection,
            "runtimeSessionReset": {
                "mode": "new_agent_run",
                "sourceProviderSessionReused": False,
                "sourceOAuthLeaseReused": False,
            },
            "branch": {
                "branchId": branch_id,
                "branchTurnId": branch_turn_id,
                "parentBranchId": branch.parent_branch_id,
                "parentTurnId": turn.parent_turn_id or branch.parent_turn_id,
                "rootCheckpointRef": turn.source_checkpoint_ref,
                "gitWorkBranch": binding.work_branch,
            },
        }
        agent_request = AgentExecutionRequest(
            agentKind="external",
            agentId="omnigent",
            executionProfileRef=profile.profile_id,
            correlationId=branch_turn_id,
            idempotencyKey=launch_key,
            instructionRef=turn.instruction_ref,
            stepExecution=step_launch,
            checkpointRecovery={
                "recoveryAction": "branch_required",
                "omnigentCheckpoint": checkpoint.omnigent.model_dump(
                    by_alias=True, mode="json", exclude_none=True
                ),
                "immutableSource": source_immutable,
                "immutableRequested": requested_immutable,
            },
            inputRefs=list(
                dict.fromkeys(
                    [
                        turn.instruction_ref,
                        context_ref,
                        turn.source_checkpoint_ref,
                        *(
                            [remediation_context_ref]
                            if remediation_context_ref is not None
                            else []
                        ),
                    ]
                )
            ),
            workspaceSpec={
                "workspaceLocator": {
                    "kind": "sandbox",
                    "workspaceId": locator_id,
                    "relativePath": "repo",
                },
                "repository": binding.repository,
                "startingBranch": binding.base_branch,
                "targetBranch": binding.work_branch,
                "checkoutCommit": binding.base_commit,
            },
            parameters={
                **compact_runtime_selection,
                "repository": binding.repository,
                "startingBranch": binding.base_branch,
                "targetBranch": binding.work_branch,
                "publishMode": destination_publish_mode,
                "model": model,
                "effort": effort,
                "omnigent": {
                    **(
                        dict(runtime_selection.get("omnigent") or {})
                        if isinstance(runtime_selection.get("omnigent"), Mapping)
                        else {}
                    ),
                    "target": {
                        "profileRef": policy_snapshot["boundaries"]["execution"][
                            "profileRef"
                        ],
                        "launchPolicyRef": checkpoint.omnigent.launch_policy_ref,
                    }
                },
                **(
                    {"followUpRetrieval": follow_up_retrieval}
                    if follow_up_retrieval is not None
                    else {}
                ),
            },
        )
        manifest = {
            "schemaVersion": "checkpoint-branch-step-execution/v1",
            "identity": step_launch,
            "agentRunWorkflowId": identity.agent_run_workflow_id,
            "executionOwnerWorkflowId": identity.workflow_id,
            "agentExecutionRequest": agent_request.model_dump(
                by_alias=True, mode="json", exclude_none=True
            ),
        }
        manifest_bytes = json.dumps(
            manifest, sort_keys=True, separators=(",", ":")
        ).encode()
        manifest_ref = await self._write_artifact(
            content_type="application/vnd.moonmind.step-execution-manifest+json",
            payload=manifest_bytes,
            kind="output.branch_turn.step_execution_manifest.json",
            branch_turn_id=branch_turn_id,
        )
        request_bytes = agent_request.model_dump_json(
            by_alias=True, exclude_none=True
        ).encode()
        agent_request_ref = await self._write_artifact(
            content_type="application/vnd.moonmind.agent-execution-request+json",
            payload=request_bytes,
            kind="runtime.branch_turn.agent_request.json",
            branch_turn_id=branch_turn_id,
        )
        diagnostics = {
            "schemaVersion": "checkpoint-branch-launch-diagnostics/v1",
            "validation": "passed",
            "executionOwner": WORKFLOW_TYPE,
            "sourceAuthorityValidatedBeforeMutation": True,
            "sourceSessionReused": False,
            "sourceOAuthLeaseReused": False,
            **(
                {
                    "destinationAuthorityTolerances": list(
                        self._destination_authority_notes
                    )
                }
                if self._destination_authority_notes
                else {}
            ),
        }
        diagnostics_ref = await self._write_artifact(
            content_type="application/json",
            payload=json.dumps(diagnostics, sort_keys=True).encode(),
            kind="output.branch_turn.launch_diagnostics.json",
            branch_turn_id=branch_turn_id,
        )
        turn.diagnostics = {
            **(turn.diagnostics or {}),
            "operatorLaunchIdempotencyKey": request.idempotency_key,
        }
        service = CheckpointBranchService(self._session)
        claimed = await service.claim_turn_execution(
            workflow_id=workflow_id,
            branch_id=branch_id,
            branch_turn_id=branch_turn_id,
            context_bundle_ref=context_ref,
            step_execution_manifest_ref=manifest_ref,
            diagnostics_ref=diagnostics_ref,
            launch_idempotency_key=launch_key,
            created_step_execution_id=identity.step_execution_id,
            runtime_agent_run_id=identity.agent_run_workflow_id,
            agent_request_ref=agent_request_ref,
            execution_workflow_id=identity.workflow_id,
        )
        await self._session.commit()
        await self._start_claimed_turn(
            branch=branch, turn=claimed, binding=binding, checkpoint=checkpoint
        )
        await source_command.settle(
            workflow_id=checkpoint.omnigent.workflow_id,
            idempotency_key=turn.idempotency_key,
            outcome=ControlPlaneOutcome.APPLIED,
            result_ref=manifest_ref,
        )
        await self._session.refresh(claimed)
        return claimed

    async def _start_claimed_turn(
        self,
        *,
        branch: WorkflowCheckpointBranch,
        turn: WorkflowCheckpointBranchTurn,
        binding: WorkflowCheckpointBranchGitBinding,
        checkpoint: StepExecutionCheckpointModel | None = None,
    ) -> None:
        """Start or reattach after a crash between claim and Temporal start."""

        manifest_ref = str(turn.step_execution_manifest_ref or "").strip()
        if not manifest_ref:
            raise CheckpointBranchTurnLaunchError(
                "launch_claim_incomplete", "claimed turn has no execution manifest"
            )
        manifest_bytes = await self._read_ref(
            manifest_ref, field_name="stepExecutionManifestRef"
        )
        try:
            manifest = json.loads(manifest_bytes)
            agent_request = AgentExecutionRequest.model_validate(
                manifest["agentExecutionRequest"]
            )
        except Exception as exc:
            raise CheckpointBranchTurnLaunchError(
                "launch_manifest_invalid", "claimed turn manifest is invalid"
            ) from exc
        execution_workflow_id = str(
            (turn.diagnostics or {}).get("executionWorkflowId") or ""
        ).strip()
        if not execution_workflow_id:
            raise CheckpointBranchTurnLaunchError(
                "launch_claim_incomplete", "claimed turn has no owner workflow identity"
            )
        # Capture the durable claim before crossing the dispatch boundary. A
        # lost acknowledgment must not need another database read to retain it.
        claimed_execution = {
            "workflowId": branch.workflow_id,
            "runId": branch.source_run_id,
            "branchId": branch.branch_id,
            "branchTurnId": turn.branch_turn_id,
            "actionId": turn.idempotency_key,
            "checkpointRef": branch.source_checkpoint_ref,
            "instructionRef": turn.instruction_ref,
            "instructionDigest": turn.instruction_digest,
            "stepExecutionId": turn.created_step_execution_id,
            "agentRunId": turn.runtime_agent_run_id,
        }
        source = await self._session.get(
            TemporalExecutionCanonicalRecord, branch.workflow_id, populate_existing=True
        )
        if source is None:
            raise CheckpointBranchTurnLaunchError(
                "source_execution_missing", "source workflow is missing"
            )
        # Recheck at dispatch too: an older durable claim may already contain
        # a manifest that omitted the source's assessment restrictions.
        _reject_unreviewed_assessment_branch(source)
        try:
            async with self._artifact_service() as (_artifact_session, artifacts):
                await admit_checkpoint_branch_turn_instruction(
                    branch=branch,
                    turn=turn,
                    request=agent_request,
                    artifacts=artifacts,
                    principal=self._principal,
                    namespace=source.namespace,
                )
                if checkpoint is not None:
                    # Instruction admission above proves the durable graph's
                    # destination before any source restoration grants are made.
                    await self._admit_restore_inputs(
                        checkpoint=checkpoint,
                        destination_workflow_id=execution_workflow_id,
                        namespace=source.namespace,
                        artifact_service=artifacts,
                    )
                # These inputs come from the durable turn, not the request's
                # arbitrary inputRefs. They were written or validated by this
                # owner and remain required by retained launch manifests.
                selected = {
                    turn.context_bundle_ref,
                    turn.source_checkpoint_ref,
                    (turn.diagnostics or {}).get("remediationContextRef"),
                }
                await artifacts.delegate_read_access(
                    artifact_ids={
                        _artifact_id(ref, field_name="branchTurnInput")
                        for ref in selected
                        if ref
                        and ref in agent_request.input_refs
                        and not ref.startswith("artifact://omnigent/")
                    },
                    workflow_id=execution_workflow_id,
                    namespace=source.namespace,
                    access=self._access,
                )
        except CheckpointBranchTurnLaunchError:
            raise
        except Exception as exc:
            raise CheckpointBranchTurnLaunchError(
                "instruction_authority_unavailable",
                "recorded branch instruction cannot be admitted",
            ) from exc
        try:
            await self._client.start_workflow(
                workflow_type=WORKFLOW_TYPE,
                workflow_id=execution_workflow_id,
                input_args={
                    "schemaVersion": "checkpoint-branch-turn-execution/v1",
                    "workflowId": branch.workflow_id,
                    "branchId": branch.branch_id,
                    "branchTurnId": turn.branch_turn_id,
                    "principal": self._principal,
                    "sourceNamespace": source.namespace,
                    "sourceRunId": source.run_id,
                    "agentRunWorkflowId": turn.runtime_agent_run_id,
                    "agentRequest": agent_request.model_dump(
                        by_alias=True, mode="json", exclude_none=True
                    ),
                    "sourceCheckpointRef": turn.source_checkpoint_ref,
                    "instructionRef": turn.instruction_ref,
                    "workspaceLocator": agent_request.workspace_spec[
                        "workspaceLocator"
                    ],
                    "baseCommit": binding.base_commit,
                },
                search_attributes=owner_search_attributes(source),
                id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE,
            )
        except Exception as exc:
            raise CheckpointBranchTurnLaunchError(
                "execution_owner_start_failed",
                "branch turn execution owner could not be started",
                claimed_execution=claimed_execution,
            ) from exc


__all__ = [
    "BranchTurnExecutionIdentity",
    "CheckpointBranchTurnExecutionOwner",
    "CheckpointBranchTurnLaunchError",
    "WORKFLOW_TYPE",
    "admit_checkpoint_branch_turn_instruction",
    "build_branch_turn_execution_identity",
    "checkpoint_branch_turn_owner_operational",
    "get_checkpoint_branch_artifact_service",
]
