"""Harness-neutral publication for an authoritative Omnigent workspace."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import NAMESPACE_URL, uuid5

import httpx

from moonmind.auth.github_credentials import resolve_github_credential
from moonmind.omnigent.git_identity import (
    publication_git_identity_projection,
    resolve_publication_git_identity,
)
from moonmind.omnigent.harness_platform.failures import (
    HarnessPlatformError,
    HarnessPlatformFailure,
)
from moonmind.omnigent.workspace_intent import (
    authored_repository_source,
    authored_starting_branch,
)
from moonmind.publish.service import PublishResult, PublishService
from moonmind.schemas.agent_runtime_models import AgentExecutionRequest
from moonmind.schemas.workspace_locator_models import (
    WORKSPACE_LOCATOR_ADAPTER,
    WORKSPACE_LOCATOR_UNSUPPORTED,
    SandboxWorkspaceLocator,
)
from moonmind.utils.logging import redact_sensitive_text
from moonmind.workflows.adapters.github_service import GitHubService
from moonmind.workflows.temporal.runtime.command_runner import run_runtime_command
from moonmind.workflows.temporal.runtime.git_auth import (
    build_github_token_git_environment,
)
from moonmind.workflows.temporal.runtime.workspace_locators import (
    SandboxWorkspaceRecordStore,
    resolve_sandbox_workspace_locator,
)

_LOGGER = logging.getLogger(__name__)


class BranchPublishModeError(ValueError):
    """Fail-closed publication-spelling error raised before any mutation."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


_BRANCH_PUBLISH_ALIASES = {
    "pr": "pull_request",
    "pull-request": "pull_request",
    "pullrequest": "pull_request",
}
_BRANCH_PUBLISH_DESTINATION_MODES = {
    "none": "none",
    "branch": "branch",
    "pull_request": "pr",
}


def compile_branch_publish_mode(value: Any) -> str:
    """Compile one stored branch publish intent to its canonical mode.

    This is the shared spelling owner for checkpoint-branch publication: the
    branch API persists ``none``/``branch``/``pull_request`` while older rows
    and adjacent surfaces may carry historical spellings (``pr``,
    ``pull-request``). Unknown spellings fail closed so an unrecognized intent
    can never become a publication grant.

    A work branch is not a new publication grant: skill/managed-owned ``auto``
    intent resolves to the read-only ``none`` default because the branch path
    has no downstream auto-resolution evidence to decide from, and compare
    stays read-only.
    """

    if value is None:
        return "none"
    if not isinstance(value, str):
        raise BranchPublishModeError(
            "publish_intent_unsupported",
            f"stored publish intent {value!r} is unsupported",
        )
    normalized = value.strip().lower()
    if normalized in {"", "none"}:
        return "none"
    if normalized == "branch":
        return "branch"
    if normalized in _BRANCH_PUBLISH_ALIASES:
        return _BRANCH_PUBLISH_ALIASES[normalized]
    if normalized == "pull_request":
        return "pull_request"
    if normalized == "auto":
        return "none"
    raise BranchPublishModeError(
        "publish_intent_unsupported",
        f"stored publish intent {value!r} is unsupported",
    )


def branch_publish_mode_for_destination(canonical: str) -> str:
    """Translate one canonical branch mode to the shared publisher spelling.

    The shared workspace publisher acts on ``{"branch", "pr"}``. Translating
    at this handoff keeps an authorized ``pull_request`` branch intent from
    being silently skipped downstream, without changing the branch-canonical
    spelling persisted in runtime selection, manifests, or API projections.
    """

    try:
        return _BRANCH_PUBLISH_DESTINATION_MODES[canonical]
    except KeyError as exc:
        raise BranchPublishModeError(
            "publish_intent_unsupported",
            f"stored publish intent {canonical!r} is unsupported",
        ) from exc
_REMOTE_READ_ATTEMPTS = 4
# Git collapses libcurl errors into exit 128 and exposes no typed transport
# status. Classify only its anchored pre-connection diagnostic at this CLI
# boundary; unknown, authentication, TLS, and repository errors fail closed.
_PRE_CONNECTION_FAILURE = re.compile(
    r"\Afatal: unable to access '[^'\n]+': "
    r"(?:Could not resolve (?:host|proxy): [^\n]+|Failed to connect to [^\n]+)\s*\Z"
)
# Remote-side and transport diagnostics a git hosting outage produces on any
# remote command, including push. This only selects a longer backoff inside the
# already-bounded publication retry; authentication, permission, rule, and
# ref-update rejections stay on the short schedule.
_TRANSIENT_REMOTE_FAILURE = re.compile(
    r"The requested URL returned error: 5\d\d"
    r"|RPC failed; (?:HTTP 5\d\d|curl (?:18|52|55|56|92)\b)"
    r"|the remote end hung up unexpectedly"
    r"|unexpected disconnect while reading sideband packet"
    r"|\bearly EOF\b"
    r"|remote: Internal Server Error"
    r"|Could not resolve (?:host|proxy): "
    r"|Failed to connect to "
    r"|Connection reset by peer"
    r"|(?:Connection|Operation) timed out"
)


def publication_failure_is_transient(message: str) -> bool:
    """Whether a publication failure reports a remote outage, not a rejection."""

    return bool(_TRANSIENT_REMOTE_FAILURE.search(message or ""))


def logical_publication_identity(request: AgentExecutionRequest) -> str:
    """Name a step's repository publication independently of its attempt.

    Every Step Execution of one logical step publishes the same candidate. A
    successor after an interrupted attempt therefore reaches the predecessor's
    pushed branch through the publisher's remote lease instead of pushing
    another one. Requests keyed by anything other than their Step Execution's
    agent operation (for example a checkpoint branch turn) keep that key.
    """

    launch = request.step_execution
    if (
        launch is not None
        and request.idempotency_key == f"{launch.step_execution_id}:agent_execute"
    ):
        return (
            f"{launch.workflow_id}:{launch.run_id}:"
            f"{launch.logical_step_id}:publication"
        )
    return request.idempotency_key


def _owned_candidate_authored_base(
    accepted_published_head: Mapping[str, Any] | None,
    *,
    current_workflow_id: str,
    repository: str,
    candidate_branch: str,
) -> str | None:
    """Return the authored base when the workspace is on this run's candidate.

    Only the run-owned accepted head can name its candidate and the base it was
    published over. Handoffs recorded before that base was carried return
    ``None`` and keep their original publication path.
    """

    if not isinstance(accepted_published_head, Mapping):
        return None
    if (
        accepted_published_head.get("workflowId") != current_workflow_id
        or accepted_published_head.get("repository") != repository
        or accepted_published_head.get("branch") != candidate_branch
    ):
        return None
    authored_base = str(accepted_published_head.get("baseBranch") or "").strip()
    if not authored_base or authored_base == candidate_branch:
        return None
    return authored_base


class OmnigentWorkspacePublicationService:
    """Publish and remotely verify one typed Omnigent sandbox workspace."""

    def __init__(
        self,
        workspace_root: str | Path | None = None,
        *,
        artifact_gateway=None,
        repository_credential_service=None,
        execution_plan_store=None,
        runtime_binding_store=None,
    ) -> None:
        self._artifacts = artifact_gateway
        self._repository_credentials = repository_credential_service
        self._plans = execution_plan_store
        self._runtime_bindings = runtime_binding_store
        self._workspace_root = Path(
            workspace_root or os.getenv("WORKFLOW_WORKSPACE_ROOT", "/work/agent_jobs")
        ).resolve()

    def resolve_request_workspace(self, request: AgentExecutionRequest, *, must_exist=True) -> Path:
        """Resolve only the workspace attested for this exact workflow step."""
        from moonmind.omnigent.codex_execution_decisions import request_identity
        from moonmind.omnigent.realizers.turn_delivery import execution_identity
        workflow_id, step_id = request_identity(request)
        if step_id is None:
            workflow_id, step_id = execution_identity(request)
        locator = WORKSPACE_LOCATOR_ADAPTER.validate_python(
            (request.workspace_spec or {}).get("workspaceLocator")
        )
        if not isinstance(locator, SandboxWorkspaceLocator):
            raise HarnessPlatformError("local workspace authority is required", code=WORKSPACE_LOCATOR_UNSUPPORTED)
        expected_id = hashlib.sha256(f"{workflow_id}:{step_id}".encode()).hexdigest()[:24]
        return resolve_sandbox_workspace_locator(
            locator, workspace_root=self._workspace_root,
            expected_workspace_id=expected_id,
            owner_record=SandboxWorkspaceRecordStore(self._workspace_root).load(expected_id),
            expected_workflow_id=workflow_id, expected_step_execution_id=step_id,
            must_exist=must_exist,
        )

    def _owned_sandbox_workspace_id(self, request: AgentExecutionRequest) -> str:
        from moonmind.omnigent.realizers.turn_delivery import execution_identity
        workflow_id, step_id = execution_identity(request)
        locator = WORKSPACE_LOCATOR_ADAPTER.validate_python(
            (request.workspace_spec or {}).get("workspaceLocator")
        )
        expected_id = hashlib.sha256(f"{workflow_id}:{step_id}".encode()).hexdigest()[:24]
        if not isinstance(locator, SandboxWorkspaceLocator) or locator.workspace_id != expected_id:
            raise HarnessPlatformError("local workspace authority is required", code=WORKSPACE_LOCATOR_UNSUPPORTED)
        return expected_id

    async def retain_unsaved_request_workspace(self, request, *, reason_code):
        """Record that this execution's workspace is the only copy of its work."""
        workspace_id = self._owned_sandbox_workspace_id(request)
        return await asyncio.to_thread(
            SandboxWorkspaceRecordStore(self._workspace_root).mark_unsaved,
            workspace_id, reason_code=reason_code, recorded_at=datetime.now(UTC),
        )

    async def release_unsaved_request_workspace(self, request):
        """Return a durably saved workspace to ordinary retention."""
        workspace_id = self._owned_sandbox_workspace_id(request)
        await asyncio.to_thread(
            SandboxWorkspaceRecordStore(self._workspace_root).clear_unsaved, workspace_id
        )

    async def restore_saved_request_workspace(self, request, saved):
        """Resume the same finalization owner after its local volume was lost."""
        from moonmind.omnigent.realizers.turn_delivery import execution_identity
        from moonmind.workflows.skills.run_projection import (
            step_execution_artifact_access,
        )
        from moonmind.workflows.temporal.runtime.workspace_locators import (
            SandboxWorkspaceRecord,
        )

        identity = request.step_execution
        if identity is None or not saved.get("checkpointRef") or self._artifacts is None:
            raise HarnessPlatformError("Saved work lacks an immutable resume checkpoint", code="WORKSPACE_RESTORE_UNAVAILABLE")
        workflow_id, step_id = execution_identity(request)
        locator = WORKSPACE_LOCATOR_ADAPTER.validate_python(request.workspace_spec["workspaceLocator"])
        expected_id = hashlib.sha256(f"{workflow_id}:{step_id}".encode()).hexdigest()[:24]
        if not isinstance(locator, SandboxWorkspaceLocator) or locator.workspace_id != expected_id or locator.relative_path != "repo":
            raise HarnessPlatformError("Saved workspace owner differs from the admitted execution", code=WORKSPACE_LOCATOR_UNSUPPORTED)
        # The admitted binding and artifact source are authoritative even if the
        # disposable volume (including its local owner record) was lost.
        SandboxWorkspaceRecordStore(self._workspace_root).ensure(
            SandboxWorkspaceRecord(expected_id, workflow_id, step_id, "repo"))
        self.resolve_request_workspace(request, must_exist=False)
        source = {"workflowId": identity.workflow_id, "runId": identity.run_id,
                  "logicalStepId": identity.logical_step_id, "executionOrdinal": identity.execution_ordinal}
        plan = request.omnigent_execution_plan or identity.omnigent_execution_plan
        if plan is None:
            raise HarnessPlatformError("Finalization restore requires its original execution plan", code="WORKSPACE_RESTORE_UNAVAILABLE")
        # Match initial preparation: a frozen local-source plan carries its
        # Git history in the checkpoint, not in a cloneable remote repository.
        # Never reopen the authored local path during finalization recovery.
        local_initial_source = False
        if self._plans is not None:
            from moonmind.omnigent.harness_platform.execution_plan import (
                verify_execution_plan_envelope,
            )

            stored = await self._plans.load(plan.plan_ref)
            if stored is None:
                raise HarnessPlatformError(
                    "Finalization restore requires its frozen execution plan",
                    code="WORKSPACE_RESTORE_UNAVAILABLE",
                )
            admitted = verify_execution_plan_envelope(stored)
            if admitted.planRef != plan.plan_ref:
                raise HarnessPlatformError(
                    "Finalization restore execution plan differs from its binding",
                    code="WORKSPACE_RESTORE_UNAVAILABLE",
                )
            local_initial_source = bool(
                admitted.payload.resolvedTools.get("initialRepositorySource")
            )
        access = await step_execution_artifact_access(request)
        return await self._artifacts.restore_checkpoint(
            isolate_git=local_initial_source,
            authority_root=self._workspace_root,
            access=access,
            restore_request={
                "schemaVersion": "v1",
                "recoveryIdentity": source,
                "source": {
                    **source,
                    "checkpointRef": saved["checkpointRef"],
                    "checkpointBoundary": "after_execution",
                    "sourceWorkspaceLocator": locator.model_dump(by_alias=True),
                },
                "checkpoint": {
                    key: saved[key]
                    for key in (
                        "kind",
                        "baseCommit",
                        "archiveRef",
                        "archiveDigest",
                        "manifestRef",
                        "manifestDigest",
                    )
                },
                "destination": {
                    **locator.model_dump(by_alias=True),
                    "stepExecutionId": step_id,
                    "repository": (
                        None if local_initial_source else authored_repository_source(request)
                    ),
                },
                "workspacePolicy": "restore_publication_candidate",
                "resumePhase": "resume_publication",
                "capabilitySetVersion": "omnigent-plan/v1",
                "capabilityDigest": plan.plan_digest,
                "idempotencyKey": request.idempotency_key + ":restore-finalization",
            },
        )

    async def inspect_request_terminal(self, request: AgentExecutionRequest):
        from moonmind.workflows.terminal_evidence import evaluate_terminal_evidence
        workspace = self.resolve_request_workspace(request)
        return await asyncio.to_thread(
            evaluate_terminal_evidence,
            request.terminal_contract.model_dump(by_alias=True),
            workspace_path=str(workspace),
        )

    async def save_request_workspace(
        self, request: AgentExecutionRequest, *, publish_saved_work: bool = True,
    ):
        """Preserve checkpoint bytes; expose accepted captures as saved outputs.

        A live-host recovery probe is provisional until its caller confirms
        the stopped boundary. It keeps recovery bytes without publication.
        """
        from moonmind.omnigent.realizers.turn_delivery import execution_identity
        from moonmind.schemas.temporal_models import WorkspaceCheckpointCaptureInput
        from moonmind.workflows.temporal.activity_runtime import (
            TemporalSandboxActivities,
        )

        if self._artifacts is None:
            raise HarnessPlatformError("durable workspace storage is unavailable", code="WORKSPACE_SAVE_UNAVAILABLE")
        gateway = self._artifacts
        self.resolve_request_workspace(request)
        workflow_id, step_id = execution_identity(request)

        local_history = False
        admitted_local_refs = ()
        if self._plans is not None and request.omnigent_execution_plan is not None:
            from moonmind.omnigent.harness_platform.execution_plan import (
                verify_execution_plan_envelope,
            )

            stored = await self._plans.load(request.omnigent_execution_plan.plan_ref)
            if stored is None:
                raise HarnessPlatformError(
                    "saving work requires its frozen execution plan",
                    code="WORKSPACE_SAVE_UNAVAILABLE",
                )
            admitted = verify_execution_plan_envelope(stored)
            initial_source = admitted.payload.resolvedTools.get(
                "initialRepositorySource"
            )
            local_history = bool(initial_source)
            if initial_source:
                from moonmind.workflows.temporal.runtime.initial_repository_source import (
                    InitialRepositorySourceSnapshot,
                )

                snapshot = InitialRepositorySourceSnapshot.model_validate(
                    initial_source
                )
                raw_source = await gateway.read_admitted_input(
                    snapshot.artifact_ref, request=request
                )
                if (
                    "sha256:" + hashlib.sha256(raw_source).hexdigest()
                    != snapshot.content_digest
                ):
                    raise HarnessPlatformError(
                        "initial source descriptor changed",
                        code="WORKSPACE_SAVE_UNAVAILABLE",
                    )
                source = json.loads(raw_source)
                if source.get("kind") != "initial_repository_source" or not isinstance(
                    source.get("gitRefs"), dict
                ):
                    raise HarnessPlatformError(
                        "initial source reference authority is missing",
                        code="WORKSPACE_SAVE_UNAVAILABLE",
                    )
                admitted_local_refs = tuple(source["gitRefs"])

        verified_manifests = {}

        class Capture(TemporalSandboxActivities):
            def _capture_git_history(self, workspace, head, *, high_security_mode):
                if not local_history:
                    return super()._capture_git_history(
                        workspace, head, high_security_mode=high_security_mode
                    )
                from moonmind.workflows.temporal.runtime.checkpoint_history import (
                    capture_initial_source_successor_history,
                )
                from moonmind.workflows.temporal.runtime.git_auth import (
                    build_isolated_git_environment,
                )

                # Tracking refs are useful local state, not permission to fetch
                # a vanished source. Every successor save carries its objects.
                return capture_initial_source_successor_history(
                    workspace,
                    head,
                    high_security_mode=high_security_mode,
                    admitted_refs=admitted_local_refs,
                    env=build_isolated_git_environment(None, base_env=dict(os.environ)),
                )

            async def _put_checkpoint_bytes(self, payload, *, content_type, metadata=None):
                name = str((metadata or {}).get("artifact_kind") or "checkpoint")
                ref = await gateway.write_bytes(
                    request=request,
                    name=name,
                    payload=payload,
                    content_type=content_type,
                    link_type="evidence.recovery",
                )
                if name not in getattr(gateway, "verified_checkpoint_kinds", ()):
                    if await gateway.read_bytes(ref) != payload:
                        raise ValueError(
                            "Remote checkpoint bytes differ from the saved candidate"
                        )
                compact = "artifact://" + ref.removeprefix("artifact:").removeprefix("//")
                if name == "checkpoint_manifest":
                    verified_manifests[compact] = payload
                return compact

        identity = request.step_execution
        if identity is None:
            raise HarnessPlatformError("Saving work requires the admitted Step Execution identity", code="WORKSPACE_SAVE_UNAVAILABLE")
        try:
            capture = await Capture(
                workspace_root=self._workspace_root
            ).workspace_capture_checkpoint(
                WorkspaceCheckpointCaptureInput(
                    identity={
                        "workflowId": identity.workflow_id,
                        "runId": identity.run_id,
                        "logicalStepId": identity.logical_step_id,
                        "executionOrdinal": identity.execution_ordinal,
                    },
                    boundary="after_execution",
                    kind="worktree_archive",
                    workspaceLocator=request.workspace_spec["workspaceLocator"],
                    artifactNamespace=workflow_id,
                    idempotencyKey=f"{request.idempotency_key}:saved-work",
                    includeUntracked=True,
                )
            )
        except (ValueError, RuntimeError) as exc:
            if isinstance(exc, HarnessPlatformError):
                raise
            raise HarnessPlatformError(
                "Workspace checkpoint capture failed: "
                + redact_sensitive_text(str(exc))[:1000],
                code=HarnessPlatformFailure.OMNIGENT_WORKSPACE_SAVE_FAILED,
            ) from exc
        if capture.get("status") != "captured":
            raise HarnessPlatformError(
                "Workspace checkpoint capture failed: "
                + redact_sensitive_text(
                    str(
                        capture.get("summary")
                        or capture.get("failureCode")
                        or "unknown capture failure"
                    )
                )[:1000],
                code=HarnessPlatformFailure.OMNIGENT_WORKSPACE_SAVE_FAILED,
            )
        workspace_evidence = capture["workspace"]
        # The generic plan already owns immutable task inputs. Retain a complete
        # canonical checkpoint instead of leaving an archive with no resume input.
        plan = request.omnigent_execution_plan or identity.omnigent_execution_plan
        if plan is not None:
            from moonmind.schemas.temporal_models import (
                STEP_EXECUTION_CHECKPOINT_CONTENT_TYPE,
                StepExecutionIdentityModel,
            )
            from moonmind.workflows.temporal.step_checkpoints import (
                build_step_checkpoint_payload,
            )

            seed_receipts, seed_source = {}, None
            if self._runtime_bindings is not None:
                from moonmind.omnigent.runtime_bindings import (
                    codex_seed_checkpoint_evidence, stable_binding_id,
                )
                capacity = request.admitted_provider_capacity
                binding_ref = stable_binding_id(
                    execution_plan_ref=plan.plan_ref,
                    idempotency_key=request.idempotency_key,
                    admission_epoch=capacity.admission_epoch if capacity else 0,
                )
                source_binding = await self._runtime_bindings.get(binding_ref)
                if source_binding is not None:
                    seed_receipts, seed_source = codex_seed_checkpoint_evidence(
                        source_binding, plan_ref=plan.plan_ref,
                        step=request.step_execution,
                    )

            payload = build_step_checkpoint_payload(
                identity=StepExecutionIdentityModel(
                    workflowId=identity.workflow_id,
                    runId=identity.run_id,
                    logicalStepId=identity.logical_step_id,
                    executionOrdinal=identity.execution_ordinal,
                ),
                boundary="after_execution",
                task_input_snapshot_ref=plan.task_input_snapshot_ref,
                workspace=workspace_evidence,
                created_at=datetime.now(UTC),
                plan_ref=plan.plan_artifact_ref,
                plan_digest=plan.plan_digest,
                prepared_input_refs=identity.prepared_input_refs,
                codex_file_seed_receipts=seed_receipts,
                codex_file_seed_source=seed_source,
            )
            ref = await Capture(
                workspace_root=self._workspace_root
            )._put_checkpoint_bytes(
                json.dumps(payload, sort_keys=True, separators=(",", ":")).encode(),
                content_type=STEP_EXECUTION_CHECKPOINT_CONTENT_TYPE,
                metadata={"artifact_kind": "step_execution_checkpoint"},
            )
            # This is preservation evidence, not completion or write authority.
            # Keep it outside the versioned checkpoint payload so admitted
            # checkpoints retain their existing reader contract.
            recovery = await self._repository_recovery_evidence(
                request, workspace_evidence
            )
            workspace_evidence = {
                **workspace_evidence,
                "checkpointRef": ref,
                "recoveryEvidence": recovery,
            }
        if not publish_saved_work:
            return workspace_evidence
        saved = {
            **workspace_evidence,
            **await self._index_saved_workspace(
                request, workspace_evidence,
                manifest_bytes=verified_manifests[workspace_evidence["manifestRef"]],
            ),
        }
        # Only this stopped-boundary save proves another copy exists; a live
        # probe can be followed by more work. Cleanup relies on it under pressure.
        try:
            await asyncio.to_thread(
                SandboxWorkspaceRecordStore(self._workspace_root).mark_saved,
                self._owned_sandbox_workspace_id(request),
                recorded_at=datetime.now(UTC),
            )
        except OSError as exc:
            # Cleanup eligibility cannot invalidate the durable bytes/index.
            # Without a current marker the janitor keeps ordinary retention.
            _LOGGER.warning(
                "Saved workspace cleanup marker could not be refreshed: %s",
                redact_sensitive_text(str(exc)),
            )
        return saved

    async def _index_saved_workspace(self, request, saved, *, manifest_bytes):
        """Index already verified checkpoint bytes for independent publication.

        Sandbox checkpoints keep their existing restore schema. Publication's
        file identity uses the managed capture entry shape, so normalize that
        identity without capturing files again or inventing a Git delta.
        """
        from moonmind.schemas.saved_work_models import (
            build_saved_work_manifest,
            commit_saved_work_manifest,
            describe_output_claim,
            workspace_content_digest,
        )
        from moonmind.security.outbound_scan import (
            OutboundBundleItem,
            resolve_high_security_mode,
            scan_outbound_bundle,
        )

        if "sha256:" + hashlib.sha256(manifest_bytes).hexdigest() != saved["manifestDigest"]:
            raise ValueError("Saved checkpoint manifest differs from its capture")
        checkpoint = json.loads(manifest_bytes)
        if (
            checkpoint.get("archiveRef") != saved["archiveRef"]
            or checkpoint.get("archiveDigest") != saved["archiveDigest"]
            or workspace_content_digest(checkpoint["entries"]) != saved["workspaceDigest"]
        ):
            raise ValueError("Saved checkpoint does not index the captured archive")
        entries = []
        for entry in checkpoint["entries"]:
            normalized = {
                "path": entry["path"],
                "type": entry["type"],
                "mode": format(int(entry["mode"], 8), "06o"),
            }
            if entry["type"] == "file":
                normalized.update(size=entry["bytes"], sha256=entry["digest"].removeprefix("sha256:"))
            elif entry["type"] == "symlink":
                target = os.fsencode(entry["target"])
                normalized.update(size=len(target), sha256=hashlib.sha256(target).hexdigest(), linkTarget=entry["target"])
            else:
                raise ValueError("Saved checkpoint contains an unsupported entry")
            entries.append(normalized)
        identity = request.step_execution
        high_security = resolve_high_security_mode()
        plan = getattr(request, "omnigent_execution_plan", None) or getattr(
            identity, "omnigent_execution_plan", None
        )
        manifest = build_saved_work_manifest(
            capture_id=f"{request.idempotency_key}:saved-work",
            identity={
                "workflowId": identity.workflow_id,
                "runId": identity.run_id,
                "logicalStepId": identity.logical_step_id,
                "executionOrdinal": identity.execution_ordinal,
                "boundary": "after_execution",
            },
            source={
                "kind": "sandbox-workspace",
                **(
                    {
                        "taskInputSnapshotRef": plan.task_input_snapshot_ref,
                        "taskInputSnapshotDigest": plan.task_input_snapshot_digest,
                    }
                    if plan is not None
                    else {}
                ),
            },
            content_digest=saved["archiveDigest"],
            file_manifest_digest=workspace_content_digest(entries),
            capture_policy={"includeUntracked": True, "includeIgnored": False},
            required_formats=["full_snapshot"],
            outputs=[
                describe_output_claim(
                    fmt="full_snapshot",
                    status="self_contained",
                    ref=saved["archiveRef"],
                    digest=saved["archiveDigest"],
                )
            ],
            exclusions=[
                {"path": path, "reason": "capture-policy"}
                for path in checkpoint.get("excludedPaths", [])
            ],
            # The checkpoint owner rejects blocked exports but does not retain
            # its aggregate scan result (binary coverage can be limited).
            scan={
                "disposition": "unknown" if high_security else "not_scanned",
                "manifestScan": "allow" if high_security else "not_scanned",
            },
            quiescence={
                "verified": True,
                "mechanism": "checked archive file fingerprints",
            },
            artifact_scope="checkpoint_archive",
            retention_ref="artifact-ownership",
        )
        manifest["limitations"] = [
            "Capture exclusions are enforced, but the checkpoint does not enumerate every excluded path."
        ]
        manifest.pop("manifestDigest", None)
        manifest["manifestDigest"] = "sha256:" + hashlib.sha256(
            json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        payload = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
        if not scan_outbound_bundle(
            [OutboundBundleItem(location="checkpoint.saved-work", content=payload.decode())],
            high_security_mode=high_security,
        ).allowed:
            raise ValueError("Saved-work metadata failed outbound secret scanning")
        committed = commit_saved_work_manifest(
            manifest, required_refs_available={"checkpoint_archive": True, "checkpoint_manifest": True},
        )
        if committed["status"] != "committed":
            raise ValueError("Saved-work manifest is incomplete")
        # All referenced bytes have been saved and verified before the index
        # becomes a listed output. Failure still belongs to save-or-retain.
        ref = await self._artifacts.write_bytes(
            request=request, name="saved_work_manifest", payload=payload,
            content_type="application/vnd.moonmind.saved-work-manifest+json;version=1",
            link_type="checkpoint.saved_work",
        )
        return {"savedWorkRef": ref, "savedWorkDigest": "sha256:" + hashlib.sha256(payload).hexdigest()}

    async def _repository_recovery_evidence(self, request, saved):
        """Bind clean-worktree observation to the remotely verified archive.

        Failure to obtain this auxiliary proof must never invalidate a saved
        checkpoint. The claim reconciler owns repeatable remote ancestry reads;
        a clean checkout alone does not grant release or publication authority.
        """
        try:
            from moonmind.omnigent.repository_sources import normalize_repository_source

            workspace = self.resolve_request_workspace(request)
            repository = authored_repository_source(request)
            if not repository:
                return {"reasonCode": "repository_unavailable"}
            _, origin, _ = await self._run(
                "git",
                "-c",
                f"safe.directory={workspace}",
                "-C",
                str(workspace),
                "config",
                "--get",
                "remote.origin.url",
            )
            if (
                normalize_repository_source(origin.strip())[0].casefold()
                != normalize_repository_source(repository)[0].casefold()
            ):
                return {"reasonCode": "repository_authority_changed"}

            async def run(command, *, check=True):
                code, out, err = await self._run(
                    command[0],
                    "-c",
                    f"safe.directory={workspace}",
                    "-C",
                    str(workspace),
                    *command[1:],
                    check=check,
                )
                return SimpleNamespace(returncode=code, stdout=out, stderr=err)

            status = await run(
                ["git", "status", "--porcelain", "--untracked-files=all"]
            )
            if status.stdout.strip():
                return {"reasonCode": "saved_work_requires_recovery"}
            base = authored_starting_branch(request)
            if not base:
                base = (
                    (await run(["git", "symbolic-ref", "refs/remotes/origin/HEAD"]))
                    .stdout.strip()
                    .removeprefix("refs/remotes/origin/")
                )
            head = (await run(["git", "rev-parse", "HEAD"])).stdout.strip()
            status = await run(
                ["git", "status", "--porcelain", "--untracked-files=all"]
            )
            if status.stdout.strip() or head != saved.get("headCommit"):
                return {"reasonCode": "workspace_changed_during_observation"}
            return {
                "schemaVersion": "repository-worktree-state/v1",
                "worktreeClean": True,
                "repository": repository,
                "headSha": head,
                "baseBranch": base,
                "checkpointArchiveDigest": saved["archiveDigest"],
            }
        except Exception as exc:  # noqa: BLE001 -- auxiliary proof cannot invalidate saved work
            return {"reasonCode": "no_work_unverified", "errorType": type(exc).__name__}

    @staticmethod
    async def _run(
        *args: str,
        env: Mapping[str, str] | None = None,
        check: bool = True,
        machine_stdout: bool = False,
    ) -> tuple[int, str, str]:
        code, stdout, stderr = await run_runtime_command(
            args,
            env=env,
            timeout_seconds=600,
            output_limit_bytes=4096,
            # Structured local Git evidence is parsed privately, never logged.
            # Over-limit evidence raises instead of yielding a truncated prefix.
            binary_stdout_limit_bytes=(8 * 1024 * 1024 if machine_stdout else None),
        )
        output = stdout.decode(
            "utf-8", errors="surrogateescape" if machine_stdout else "replace"
        )
        error = stderr.decode("utf-8", errors="replace")
        if check and code != 0:
            detail = redact_sensitive_text(error or output or "git failed")
            raise HarnessPlatformError(
                f"repository publication command failed: {detail[:512]}",
                code="OMNIGENT_REPOSITORY_PUBLICATION_FAILED",
                transient=publication_failure_is_transient(detail),
            )
        return code, output, error

    @staticmethod
    async def _verified_no_commit_publication(
        *,
        run_command: Any,
        base_branch: str,
        allow_base_advance: bool = False,
    ) -> dict[str, Any]:
        """Verify saved work against the remote branch without adopting its tip.

        Owned candidate reuse requires exact equality. A no-change comparison
        against the authored base may also prove the saved head is its ancestor;
        this grants neither a new candidate nor completion-target authority.
        """

        normalized_base = str(base_branch or "").strip()
        if not normalized_base:
            raise HarnessPlatformError(
                "no-commit publication requires an authoritative base branch",
                code="OMNIGENT_REPOSITORY_PUBLICATION_UNVERIFIED",
            )
        head_result = await run_command(["git", "rev-parse", "HEAD"])
        head_sha = str(head_result.stdout or "").strip().lower()
        remote_ref = f"refs/heads/{normalized_base}"
        remote_result = await run_command(
            ["git", "ls-remote", "--heads", "origin", remote_ref],
            check=False,
        )
        remote_heads = {
            fields[0].lower()
            for line in str(remote_result.stdout or "").splitlines()
            if len(fields := line.split()) >= 2 and fields[1] == remote_ref
        }
        verified = remote_heads == {head_sha}
        if (
            not verified
            and allow_base_advance
            and getattr(remote_result, "returncode", 1) == 0
            and re.fullmatch(r"[0-9a-f]{40,64}", head_sha)
            and len(remote_heads) == 1
        ):
            remote_head = next(iter(remote_heads))
            if re.fullmatch(r"[0-9a-f]{40,64}", remote_head):
                # Fetch the exact advertised object, not another mutable tip.
                # Keep the admitted checkout and original candidate unchanged.
                await run_command(["git", "fetch", "--no-tags", "origin", remote_head])
                ancestry = await run_command(
                    ["git", "merge-base", "--is-ancestor", head_sha, remote_head],
                    check=False,
                )
                verified = getattr(ancestry, "returncode", 1) == 0
        if (
            getattr(remote_result, "returncode", 1) != 0
            or re.fullmatch(r"[0-9a-f]{40,64}", head_sha) is None
            or not verified
        ):
            raise HarnessPlatformError(
                "unchanged repository head did not match the exact remote base",
                code="OMNIGENT_REPOSITORY_PUBLICATION_UNVERIFIED",
            )
        return {
            "push_status": "no_commits",
            "push_branch": normalized_base,
            "push_base_branch": normalized_base,
            "push_head_sha": head_sha,
            "push_commit_count": 0,
            # Reachability saves the admitted revision; only equality proves
            # the exact branch tip required by existing write consumers.
            "remote_verified": remote_heads == {head_sha},
        }

    async def publish_workspace(
        self,
        *,
        workspace_locator: Mapping[str, Any],
        current_workflow_id: str,
        current_step_execution_id: str,
        publication_identity: str,
        publish_mode: str,
        base_branch: str | None,
        repository: str,
        github_token: str | None,
        commit_message: str | None = None,
        publish_base_branch: str | None = None,
        accepted_published_head: Mapping[str, Any] | None = None,
        bound_credential: Any | None = None,
        github_endpoint: str = "https://github.com",
        admitted_remote: str | None = None,
        publication_git_identity: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        normalized_mode = str(publish_mode or "none").strip().lower()
        if normalized_mode not in {"branch", "pr"}:
            return {"push_status": "skipped"}
        locator = WORKSPACE_LOCATOR_ADAPTER.validate_python(workspace_locator)
        if not isinstance(locator, SandboxWorkspaceLocator):
            raise HarnessPlatformError(
                "Omnigent repository publication requires sandbox workspace authority",
                code=WORKSPACE_LOCATOR_UNSUPPORTED,
            )
        expected_id = hashlib.sha256(
            f"{current_workflow_id}:{current_step_execution_id}".encode("utf-8")
        ).hexdigest()[:24]
        owner_record = SandboxWorkspaceRecordStore(self._workspace_root).load(
            locator.workspace_id
        )
        workspace = resolve_sandbox_workspace_locator(
            locator,
            workspace_root=self._workspace_root,
            expected_workspace_id=expected_id,
            owner_record=owner_record,
            expected_workflow_id=current_workflow_id,
            expected_step_execution_id=current_step_execution_id,
            must_exist=True,
        )
        safe_workspace = workspace.resolve(strict=True)
        token = str(github_token or "").strip()
        from moonmind.omnigent.host_services.github_credentials import (
            github_host_from_endpoint,
            normalize_github_repository_remote,
        )

        github_host = github_host_from_endpoint(github_endpoint)
        command_env = build_github_token_git_environment(
            token, base_env=os.environ, host=github_host
        )
        if token:
            command_env["GH_TOKEN"] = token
        git_user_name, git_user_email = resolve_publication_git_identity(
            publication_git_identity
        )
        command_env.update(
            {
                "GIT_AUTHOR_NAME": git_user_name,
                "GIT_COMMITTER_NAME": git_user_name,
                "GIT_AUTHOR_EMAIL": git_user_email,
                "GIT_COMMITTER_EMAIL": git_user_email,
            }
        )

        async def run_command(
            command: list[str],
            *,
            cwd: Path | None = None,
            check: bool = True,
            env: Mapping[str, str] | None = None,
            machine_stdout: bool = False,
            **_kwargs: Any,
        ) -> SimpleNamespace:
            authored = [str(part) for part in command]
            remote_read = authored[:2] in (["git", "fetch"], ["git", "ls-remote"])
            if authored and authored[0] == "git":
                authored[1:1] = [
                    "-c",
                    f"safe.directory={safe_workspace}",
                    "-C",
                    str((cwd or safe_workspace).resolve()),
                ]
            selected_env = build_github_token_git_environment(
                token,
                base_env=(dict(env) if env is not None else command_env),
                host=github_host,
            )
            if token:
                selected_env["GH_TOKEN"] = token
            # Retry the read in place, never the agent turn or publication as a
            # whole. Pushes and local mutations retain their existing authority.
            for attempt in range(1, _REMOTE_READ_ATTEMPTS + 1):
                try:
                    code, stdout, stderr = await self._run(
                        *authored,
                        env=selected_env,
                        check=False,
                        **({"machine_stdout": True} if machine_stdout else {}),
                    )
                except RuntimeError as exc:
                    if not machine_stdout or str(exc) != "binary stdout exceeds its byte bound":
                        raise
                    # Match the verifier's ordinary fail-closed Git error path.
                    code, stdout, stderr = 1, "", "Git evidence exceeds its byte bound"
                if (
                    code != 128
                    or not remote_read
                    or not _PRE_CONNECTION_FAILURE.fullmatch(stderr.strip())
                    or attempt == _REMOTE_READ_ATTEMPTS
                ):
                    break
                delay = 2**attempt
                _LOGGER.warning(
                    "Repository publication remote read transport failure; "
                    "retrying attempt %s/%s in %ss",
                    attempt + 1,
                    _REMOTE_READ_ATTEMPTS,
                    delay,
                )
                await asyncio.sleep(delay)
            if check and code != 0:
                detail = redact_sensitive_text(stderr or stdout or "git failed")
                raise HarnessPlatformError(
                    f"repository publication command failed: {detail[:512]}",
                    code="OMNIGENT_REPOSITORY_PUBLICATION_FAILED",
                    transient=publication_failure_is_transient(detail),
                )
            return SimpleNamespace(
                stdout=stdout,
                stderr=stderr,
                returncode=code,
            )

        # Remediation workspaces may be single-branch clones of the candidate.
        # Materialize the authored comparison ref through the same repository
        # credential before the publisher measures or mutates that candidate.
        if admitted_remote is not None:
            origin = await run_command(["git", "config", "--get", "remote.origin.url"])
            if (
                normalize_github_repository_remote(
                    origin.stdout.strip(), endpoint=github_endpoint
                )
                != admitted_remote
            ):
                raise HarnessPlatformError(
                    "workspace origin conflicts with admitted publication destination",
                    code="OMNIGENT_REPOSITORY_PUBLICATION_FAILED",
                )
        normalized_base = str(base_branch or "").strip()
        if not normalized_base:
            # Clone records the selected repository default in origin/HEAD.
            # Keep that selection stable even if the remote default changes.
            default_head = await run_command(
                ["git", "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD"],
                check=False,
            )
            if default_head.returncode == 0:
                default_ref = str(default_head.stdout or "").strip()
                if default_ref.startswith("refs/remotes/origin/"):
                    normalized_base = default_ref.removeprefix("refs/remotes/origin/")
            elif default_head.returncode == 1:
                remote_head = await run_command(
                    ["git", "ls-remote", "--symref", "origin", "HEAD"]
                )
                defaults = {
                    fields[1].removeprefix("refs/heads/")
                    for line in remote_head.stdout.splitlines()
                    if len(fields := line.split()) == 3
                    and fields[0] == "ref:"
                    and fields[1].startswith("refs/heads/")
                    and fields[2] == "HEAD"
                }
                if len(defaults) == 1:
                    normalized_base = defaults.pop()
            if not normalized_base:
                raise HarnessPlatformError(
                    "repository default branch could not be resolved; select a branch explicitly",
                    code="OMNIGENT_REPOSITORY_PUBLICATION_FAILED",
                )
        checkout_base = normalized_base
        # Checkout identity also identifies an accepted candidate. A PR target
        # must not replace that identity before candidate recovery is selected.
        candidate_authored_base = (
            _owned_candidate_authored_base(
                accepted_published_head,
                current_workflow_id=current_workflow_id,
                repository=repository,
                candidate_branch=normalized_base,
            )
            if normalized_mode == "pr" else None
        )
        explicit_pr_base = (
            publish_base_branch.strip()
            if normalized_mode == "pr" and isinstance(publish_base_branch, str)
            else ""
        )
        if explicit_pr_base:
            if isinstance(accepted_published_head, Mapping):
                recorded_base = str(accepted_published_head.get("baseBranch") or "").strip()
                if (
                    accepted_published_head.get("workflowId") != current_workflow_id
                    or accepted_published_head.get("repository") != repository
                    or (recorded_base and recorded_base != explicit_pr_base)
                ):
                    raise HarnessPlatformError(
                        "publication base conflicts with accepted candidate evidence",
                        code="OMNIGENT_REPOSITORY_PUBLICATION_FAILED",
                    )
                if not recorded_base:
                    # Retained handoffs predate the recorded PR base. Preserve
                    # their checkout-based reconciliation, not a newly inferred
                    # target; the existing PR must still match that old base.
                    explicit_pr_base = ""
            if candidate_authored_base is None and explicit_pr_base:
                normalized_base = explicit_pr_base
        elif (
            normalized_mode == "pr"
            and candidate_authored_base is None
            and isinstance(accepted_published_head, Mapping)
            and accepted_published_head.get("workflowId") == current_workflow_id
            and accepted_published_head.get("repository") == repository
        ):
            # A restored workspace can still name its original checkout while
            # its accepted candidate already has a different authored PR base.
            normalized_base = str(accepted_published_head.get("baseBranch") or "").strip() or normalized_base
        await run_command(["git", "check-ref-format", "--branch", normalized_base])
        await run_command(
            [
                "git",
                "fetch",
                "--no-tags",
                "origin",
                f"+refs/heads/{normalized_base}:refs/remotes/origin/{normalized_base}",
            ]
        )
        if not str(base_branch or "").strip():
            await run_command(
                [
                    "git",
                    "symbolic-ref",
                    "refs/remotes/origin/HEAD",
                    f"refs/remotes/origin/{checkout_base}",
                ]
            )
        published = None
        reconciled_pr_url = None
        # A later PR step may start on this workflow's own accepted candidate.
        # That candidate is the publication destination, never its own base:
        # fast-forward it and keep comparing against the authored base it was
        # first published over, so the PR targets that base instead of a stack.
        authored_base = candidate_authored_base
        if authored_base is not None:
            accepted_sha = str(accepted_published_head.get("headSha") or "").strip()
            candidate_tip = await run_command(
                ["git", "rev-parse", f"origin/{normalized_base}"]
            )
            lease_sha = candidate_tip.stdout.strip()
            extends_accepted = (
                re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", accepted_sha)
                is not None
            )
            if extends_accepted and lease_sha != accepted_sha:
                # The operator may fast-forward the run's PR branch between
                # steps. A checkout already built on that tip extends it; a
                # rewrite, or a move this workspace lacks, is never absorbed.
                for older, newer in ((accepted_sha, lease_sha), (lease_sha, "HEAD")):
                    ancestry = await run_command(
                        ["git", "merge-base", "--is-ancestor", older, newer],
                        check=False,
                    )
                    extends_accepted = extends_accepted and ancestry.returncode == 0
            if not extends_accepted:
                raise HarnessPlatformError(
                    "accepted publication candidate no longer matches its remote head",
                    code="OMNIGENT_REPOSITORY_PUBLICATION_UNVERIFIED",
                )
            await run_command(["git", "check-ref-format", "--branch", authored_base])
            await run_command(
                [
                    "git",
                    "fetch",
                    "--no-tags",
                    "origin",
                    f"+refs/heads/{authored_base}:refs/remotes/origin/{authored_base}",
                ]
            )
            extended = await PublishService().publish(
                job_id=uuid5(NAMESPACE_URL, publication_identity),
                instruction="Publish completed Omnigent repository work",
                commit_message=commit_message,
                # Retain the admitted tip through the publisher's remote read
                # and lease, including a move after the admission check above.
                publish_mode="branch",
                publish_base_branch=normalized_base,
                publication_branch_name=normalized_base,
                runtime_mode="omnigent",
                repo_dir=safe_workspace,
                run_command=run_command,
                repo=str(repository or "").strip() or None,
                github_token=token or None,
                bound_credential=bound_credential,
                publish_existing_commits=True,
                verify_remote=True,
                expected_remote_head_sha=lease_sha,
            )
            if extended is not None and extended.status == "skipped":
                # Unchanged candidate: reuse requires the exact remote tip.
                await self._verified_no_commit_publication(
                    run_command=run_command,
                    base_branch=normalized_base,
                )
            elif (
                extended is None
                or extended.status != "published"
                or not extended.branch_pushed
                or not extended.remote_verified
            ):
                raise HarnessPlatformError(
                    "repository publication did not produce authoritative remote evidence",
                    code="OMNIGENT_REPOSITORY_PUBLICATION_UNVERIFIED",
                )
            head = await run_command(["git", "rev-parse", "HEAD"])
            ahead = await run_command(
                ["git", "rev-list", "--count", f"origin/{authored_base}..HEAD"]
            )
            if int(ahead.stdout.strip()) == 0:
                # The authored base has integrated this candidate. Verify that
                # saved revision against the current base without granting it
                # a new candidate or attempting to rediscover the merged PR.
                return await self._verified_no_commit_publication(
                    run_command=run_command,
                    base_branch=authored_base,
                    allow_base_advance=True,
                )
            published = PublishResult(
                mode="branch",
                status="published",
                reason="Extended the workflow's accepted candidate.",
                branch_name=normalized_base,
                base_branch=authored_base,
                head_sha=head.stdout.strip(),
                branch_pushed=True,
                remote_verified=True,
                commits_ahead_of_base=int(ahead.stdout.strip()),
            )
        # A later publication step may restore the exact already-published
        # candidate and create its PR without changing tracked files. Keep that
        # accepted branch: generating a new one here strands the existing PR
        # and makes the subsequent exact-head lookup search the wrong branch.
        if (
            published is None
            and normalized_mode == "pr"
            and isinstance(accepted_published_head, Mapping)
            and accepted_published_head.get("workflowId") == current_workflow_id
            and accepted_published_head.get("repository") == repository
            and accepted_published_head.get("branch")
            and accepted_published_head.get("branch") != normalized_base
        ):
            head = await run_command(["git", "rev-parse", "HEAD"])
            status = await run_command(["git", "status", "--porcelain"])
            if (
                head.stdout.strip() == accepted_published_head.get("headSha")
                and not status.stdout.strip()
            ):
                candidate_branch = str(accepted_published_head["branch"])
                await run_command(
                    ["git", "check-ref-format", "--branch", candidate_branch]
                )
                await self._verified_no_commit_publication(
                    run_command=run_command,
                    base_branch=candidate_branch,
                )
                ahead = await run_command(
                    ["git", "rev-list", "--count", f"origin/{normalized_base}..HEAD"]
                )
                commit_count = int(ahead.stdout.strip())
                if commit_count > 0:
                    published = PublishResult(
                        mode="branch",
                        status="published",
                        reason="Reused the unchanged, remotely verified candidate.",
                        branch_name=candidate_branch,
                        base_branch=normalized_base,
                        head_sha=head.stdout.strip(),
                        branch_pushed=True,
                        remote_verified=True,
                        commits_ahead_of_base=commit_count,
                    )
        # The agent may already have opened the exact candidate's PR before
        # the first managed publication receipt exists. Reconcile that effect
        # before generating another branch, which would strand the original PR.
        if (
            published is None
            and normalized_mode == "pr"
            and accepted_published_head is None
            and repository
            and token
        ):
            status = await run_command(["git", "status", "--porcelain"])
            if not status.stdout.strip():
                head = await run_command(["git", "rev-parse", "HEAD"])
                ahead = await run_command(
                    ["git", "rev-list", "--count", f"origin/{normalized_base}..HEAD"]
                )
                if int(ahead.stdout.strip()) > 0:
                    # Read complete PR identities rather than a truncated Git
                    # ref listing or only branches still at the saved tip.
                    try:
                        observed_heads = await GitHubService().open_pull_request_heads(
                            repo=repository,
                            github_token=token,
                            endpoint=github_endpoint,
                        )
                    except (httpx.HTTPError, ValueError) as exc:
                        raise HarnessPlatformError(
                            "existing PR inventory could not be read: "
                            + redact_sensitive_text(str(exc))[:512],
                            code="OMNIGENT_REPOSITORY_PUBLICATION_UNVERIFIED",
                            transient=(
                                isinstance(exc, httpx.TransportError)
                                or isinstance(exc, httpx.HTTPStatusError)
                                and exc.response.status_code
                                in {429, 500, 502, 503, 504}
                            ),
                        ) from exc
                    candidates = []
                    local_branch = await run_command(
                        ["git", "symbolic-ref", "--quiet", "--short", "HEAD"],
                        check=False,
                    )
                    for candidate_branch, observed_sha in observed_heads.items():
                        # The saved local branch also identifies a PR whose
                        # history was rewritten rather than fast-forwarded.
                        if (
                            observed_sha != head.stdout.strip()
                            and candidate_branch != local_branch.stdout.strip()
                        ):
                            # A saved candidate may already be in an advanced
                            # PR. Inspect its exact observed object without
                            # adopting it or overwriting either revision.
                            await run_command(
                                ["git", "fetch", "--no-tags", "origin", observed_sha]
                            )
                            ancestry = await run_command(
                                [
                                    "git",
                                    "merge-base",
                                    "--is-ancestor",
                                    head.stdout.strip(),
                                    observed_sha,
                                ],
                                check=False,
                            )
                            if ancestry.returncode == 1:
                                continue
                            if ancestry.returncode != 0:
                                raise HarnessPlatformError(
                                    "existing PR ancestry could not be verified",
                                    code="OMNIGENT_REPOSITORY_PUBLICATION_UNVERIFIED",
                                )
                        candidates.append(candidate_branch)
                    matches = []
                    for candidate_branch in sorted(candidates):
                        pull_request = (
                            await GitHubService().resolve_pull_request_selector(
                                repo=repository,
                                selector=candidate_branch,
                                github_token=token,
                                expected_head_sha=head.stdout.strip(),
                                expected_base_branch=normalized_base,
                                expected_draft=False,
                                **(
                                    {"endpoint": github_endpoint}
                                    if github_endpoint != "https://github.com"
                                    else {}
                                ),
                            )
                        )
                        if pull_request.resolved and pull_request.pr_url:
                            matches.append((candidate_branch, pull_request.pr_url))
                        else:
                            raise HarnessPlatformError(
                                "existing pull request could not be reconciled: "
                                + pull_request.summary,
                                code="OMNIGENT_REPOSITORY_PUBLICATION_UNVERIFIED",
                            )
                    if len(matches) > 1:
                        raise HarnessPlatformError(
                            "multiple open pull requests hold the publication candidate",
                            code="OMNIGENT_REPOSITORY_PUBLICATION_UNVERIFIED",
                        )
                    if matches:
                        candidate_branch, reconciled_pr_url = matches[0]
                        # A concurrent move during the API lookup cannot turn
                        # the old candidate into verified publication evidence.
                        await self._verified_no_commit_publication(
                            run_command=run_command, base_branch=candidate_branch
                        )
                        published = PublishResult(
                            mode="branch",
                            status="published",
                            reason="Reconciled the candidate's existing pull request.",
                            branch_name=candidate_branch,
                            base_branch=normalized_base,
                            head_sha=head.stdout.strip(),
                            branch_pushed=True,
                            remote_verified=True,
                            commits_ahead_of_base=int(ahead.stdout.strip()),
                        )
        if published is None:
            published = await PublishService().publish(
                job_id=uuid5(NAMESPACE_URL, publication_identity),
                instruction="Publish completed Omnigent repository work",
                commit_message=commit_message,
                # PR creation remains owned by the durable parent workflow.
                publish_mode="branch",
                publish_base_branch=normalized_base,
                # Branch mode updates the authored branch. PR mode creates a
                # candidate only when there is no unchanged accepted publication.
                publication_branch_name=(
                    normalized_base if normalized_mode == "branch" else None
                ),
                runtime_mode="omnigent",
                repo_dir=safe_workspace,
                run_command=run_command,
                repo=str(repository or "").strip() or None,
                github_token=token or None,
                bound_credential=bound_credential,
                publish_existing_commits=True,
                verify_remote=True,
            )
        if published is None:
            return {"push_status": "skipped"}
        if published.status == "skipped":
            result = await self._verified_no_commit_publication(
                run_command=run_command,
                allow_base_advance=True,
                base_branch=(
                    str(published.base_branch or base_branch or "main").strip()
                    or "main"
                ),
            )
        else:
            if (
                published.status != "published"
                or not published.branch_pushed
                or not published.remote_verified
                or not published.head_sha
                or not published.branch_name
                or not published.base_branch
                or not published.commits_ahead_of_base
            ):
                raise HarnessPlatformError(
                    "repository publication did not produce authoritative remote evidence",
                    code="OMNIGENT_REPOSITORY_PUBLICATION_UNVERIFIED",
                )
            result = {
                "push_status": "pushed",
                "push_branch": published.branch_name,
                "push_base_branch": published.base_branch,
                "push_head_sha": published.head_sha,
                "push_commit_count": published.commits_ahead_of_base,
                "remote_verified": True,
                "pushRef": (
                    f"git://{str(repository or 'repository').strip()}"
                    f"/refs/heads/{published.branch_name}@{published.head_sha}"
                ),
            }
        # A shared authored base is not a candidate owned by this workflow.
        # Only the atomic head accepted by the prior publication boundary can
        # authorize discovery when this step itself published no commits.
        candidate_owned = result["push_status"] == "pushed" or (
            isinstance(accepted_published_head, Mapping)
            and accepted_published_head.get("workflowId") == current_workflow_id
            and accepted_published_head.get("repository") == repository
            and accepted_published_head.get("branch") == result["push_branch"]
            and accepted_published_head.get("headSha") == result["push_head_sha"]
        )
        if reconciled_pr_url:
            result["pull_request_url"] = reconciled_pr_url
        elif normalized_mode == "pr" and repository and token and candidate_owned:
            pull_request = await GitHubService().resolve_pull_request_selector(
                repo=str(repository).strip(),
                selector=result["push_branch"],
                github_token=token,
                expected_head_sha=result["push_head_sha"],
                expected_base_branch=result["push_base_branch"],
                expected_draft=False,
                **(
                    {"endpoint": github_endpoint}
                    if github_endpoint != "https://github.com"
                    else {}
                ),
            )
            if pull_request.resolved and pull_request.pr_url:
                result["pull_request_url"] = pull_request.pr_url
        return result

    async def publish_request_workspace(
        self,
        *,
        request: AgentExecutionRequest,
        current_workflow_id: str,
        current_step_execution_id: str,
    ) -> dict[str, Any]:
        """Resolve publication inputs at the workspace-owning boundary."""

        parameters = request.parameters if isinstance(request.parameters, dict) else {}
        publish_mode = str(parameters.get("publishMode") or "none").strip().lower()
        if publish_mode not in {"branch", "pr"}:
            return {"push_status": "skipped"}
        workspace_spec = (
            request.workspace_spec if isinstance(request.workspace_spec, dict) else {}
        )
        workspace_locator = workspace_spec.get("workspaceLocator")
        if not isinstance(workspace_locator, Mapping):
            raise HarnessPlatformError(
                "generic Omnigent repository publication requires workspace authority",
                code="OMNIGENT_REPOSITORY_PUBLICATION_FAILED",
            )
        repository = authored_repository_source(request)
        bound = None
        identity = None
        binding = request.omnigent_execution_plan
        if binding is None and request.step_execution is not None:
            binding = request.step_execution.omnigent_execution_plan
        plan_ref = binding.plan_ref if binding else parameters.get("executionPlanRef")
        if plan_ref:
            from moonmind.omnigent.harness_platform.credential_bindings import (
                plan_bindings_have_repository_authority,
            )
            from moonmind.omnigent.harness_platform.execution_plan import (
                verify_execution_plan_envelope,
            )

            if self._plans is None:
                raise HarnessPlatformError(
                    "publication plan reader is unavailable",
                    code="OMNIGENT_REPOSITORY_PUBLICATION_FAILED",
                )
            stored = await self._plans.load(plan_ref)
            if stored is None:
                raise HarnessPlatformError(
                    "publication execution plan is unavailable",
                    code="OMNIGENT_REPOSITORY_PUBLICATION_FAILED",
                )
            plan = verify_execution_plan_envelope(stored)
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
                raise HarnessPlatformError(
                    "publication binding conflicts with admitted plan",
                    code="OMNIGENT_REPOSITORY_PUBLICATION_FAILED",
                )
            if (
                parameters.get("executionPlanRef")
                and parameters["executionPlanRef"] != plan.planRef
            ):
                raise HarnessPlatformError(
                    "publication request conflicts with admitted plan",
                    code="OMNIGENT_REPOSITORY_PUBLICATION_FAILED",
                )
            if plan.payload.resolvedTools.get(
                "repositoryAccess"
            ) or plan_bindings_have_repository_authority(
                plan.payload.credentialBindings
            ):
                from moonmind.omnigent.host_services.github_credentials import (
                    github_repository_from_request,
                )

                if self._repository_credentials is None:
                    raise HarnessPlatformError(
                        "bound publication acquisition is unavailable",
                        code="OMNIGENT_REPOSITORY_PUBLICATION_FAILED",
                    )
                repository = github_repository_from_request(request)
                identity = (
                    await self._repository_credentials.admitted_repository_identity(
                        plan=plan,
                        request=request,
                        role="destination_write",
                        operation=(
                            "review_request" if publish_mode == "pr" else "branch_write"
                        ),
                        repository=repository,
                    )
                )
                bound = await self._repository_credentials.acquire_repository_use(
                    plan=plan,
                    request=request,
                    role="destination_write",
                    operation="branch_write",
                    repository=repository,
                )
                if bound is None:
                    raise HarnessPlatformError(
                        "publication requires destination credential authority",
                        code="OMNIGENT_REPOSITORY_PUBLICATION_FAILED",
                    )
        try:
            if bound is not None:
                token = bound.credential.use_now(
                    lambda material: bytes(material).decode("utf-8")
                )
                from moonmind.omnigent.host_services.github_credentials import (
                    github_clone_source_from_identity,
                )
                from moonmind.omnigent.workspace_sources import compile_workspace_source

                source = compile_workspace_source(
                    workspace_spec,
                    workflow_id=current_workflow_id,
                    step_execution_id=current_step_execution_id,
                    runtime="omnigent",
                )
                return await self.publish_workspace(
                    workspace_locator=workspace_locator,
                    current_workflow_id=current_workflow_id,
                    current_step_execution_id=current_step_execution_id,
                    publication_identity=logical_publication_identity(request),
                    publication_git_identity=await publication_git_identity_projection(
                        parameters
                    ),
                    publish_mode=publish_mode,
                    base_branch=source.repository_branch,
                    commit_message=parameters.get("commitMessage"),
                    publish_base_branch=parameters.get("publishBaseBranch"),
                    repository=identity.display_name,
                    github_token=token,
                    bound_credential=bound,
                    github_endpoint=identity.endpoint,
                    admitted_remote=github_clone_source_from_identity(identity),
                    accepted_published_head=parameters.get("acceptedPublishedHead"),
                )
            github_credential = await resolve_github_credential(repo=repository or None)
            return await self.publish_workspace(
                workspace_locator=workspace_locator,
                current_workflow_id=current_workflow_id,
                current_step_execution_id=current_step_execution_id,
                publication_identity=logical_publication_identity(request),
                publication_git_identity=await publication_git_identity_projection(
                    parameters
                ),
                publish_mode=publish_mode,
                base_branch=authored_starting_branch(request),
                commit_message=parameters.get("commitMessage"),
                publish_base_branch=parameters.get("publishBaseBranch"),
                repository=repository,
                github_token=str(github_credential.token or "").strip() or None,
                accepted_published_head=parameters.get("acceptedPublishedHead"),
            )
        finally:
            if bound is not None:
                bound.credential.clear()


__all__ = [
    "BranchPublishModeError",
    "OmnigentWorkspacePublicationService",
    "branch_publish_mode_for_destination",
    "compile_branch_publish_mode",
    "logical_publication_identity",
    "publication_failure_is_transient",
]
