"""Authoritative workspace attachment resolution and preparation."""

from __future__ import annotations

import asyncio
import ctypes
import errno
import hashlib
import json
import logging
import os
import re
import shlex
import shutil
import tempfile
import time
import uuid
from contextlib import nullcontext
from pathlib import Path
from typing import Any, Awaitable, Callable, Protocol

from moonmind.omnigent.git_identity import (
    ensure_workspace_git_identity,
    resolve_execution_git_identity,
    resolve_git_identity,
)
from moonmind.omnigent.harness_platform.failures import (
    HarnessPlatformError,
    HarnessPlatformFailure,
)
from moonmind.omnigent.host_services.git_reference_cache import (
    REFERENCE_DIRECTORY,
    GitReferenceCache,
    valid_scope,
)
from moonmind.omnigent.host_services.github_credentials import (
    github_clone_source_from_identity,
    github_host_from_endpoint,
    normalize_github_repository_remote,
)
from moonmind.omnigent.workspace_artifacts import (
    WorkspaceArtifactProjectionError,
    WorkspaceArtifactProjector,
    cleanup_import_staging,
    STAGING_PREFIX,
)
from moonmind.omnigent.workspace_publication import publication_failure_is_transient
from moonmind.omnigent.workspace_sources import (
    CompiledWorkspaceSource,
    ExistingWorkspaceGrantLedger,
    WorkspaceSourceError,
    check_source_backend_supported,
    compile_workspace_source,
    resolve_workspace_backend,
    repository_workspace_commit_sha,
    verify_existing_workspace_grant,
    verify_existing_workspace_grant_signature,
)
from moonmind.schemas.agent_runtime_models import AgentExecutionRequest
from moonmind.schemas.workspace_locator_models import SandboxWorkspaceLocator
from moonmind.security.acting_owner import current_owner_id, workflow_owner_id
from moonmind.security.operator_admission import login_mode_enabled
from moonmind.utils.workspace_paths import chown_tree, open_directory, reserved_workspace_path
from moonmind.workflows.temporal.runtime.workspace_locators import (
    SandboxWorkspaceRecord,
    SandboxWorkspaceRecordStore,
    WorkspaceLocatorResolutionError,
    resolve_sandbox_workspace_locator,
    workspace_volume_subpath,
)

_SAFE_VOLUME = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$")

_LOGGER = logging.getLogger(__name__)

# Clones have no remote side effects. Retry command timeouts and transient
# transport failures in private staging. Authentication, TLS, configuration,
# and repository errors fail immediately.
_CLONE_MAX_ATTEMPTS = 4
_PINNED_CLONE_READY = "moonmind-pinned-clone-ready"


async def _chown_restored_workspace(path: Path, uid: int, gid: int) -> None:
    """Keep the sandbox fence until an ownership handoff really stops."""
    handoff = asyncio.create_task(asyncio.to_thread(chown_tree, path, uid, gid))
    try:
        await asyncio.shield(handoff)
    except asyncio.CancelledError:
        while not handoff.done():
            try:
                await asyncio.shield(handoff)
            except asyncio.CancelledError:
                continue
            except BaseException:
                break
        # Consume a background failure without replacing cancellation or
        # releasing the fence while the ownership writer is still running.
        if not handoff.cancelled():
            handoff.exception()
        raise


def _is_transient_clone_failure(stderr: str) -> bool:
    """Return True when git stderr shows a transient transport failure."""
    return publication_failure_is_transient(stderr)


def _observed_pack_bytes(stderr: str) -> int | None:
    """Git's final Receiving objects progress gives an approximate pack size.

    Not a wire-byte counter: protocol overhead and unreported tiny packs are
    excluded. Keep only numeric estimates, never the raw progress or paths.
    """
    units = {"bytes": 1, "KiB": 1024, "MiB": 1024**2, "GiB": 1024**3}
    sizes = [
        int(float(number) * units[unit])
        for number, unit in re.findall(
            r"(?:^|[\r\n])Receiving objects: *100% \(\d{1,12}/\d{1,12}\), ([0-9]{1,9}(?:\.[0-9]{1,3})?) (bytes|KiB|MiB|GiB)",
            stderr,
        )
    ]
    return sum(sizes) if sizes else None


def _requires_repository_clone(source: CompiledWorkspaceSource) -> bool:
    """A content overlay clones only when it has an admitted repository base."""
    return source.kind == "repository" or bool(
        source.kind in {"artifact", "checkpoint"}
        and source.repository_ref
        and source.repository_branch
    )


class DaemonCommandRunner(Protocol):
    def __call__(
        self,
        argv: list[str],
        input_bytes: bytes | None = None,
    ) -> Awaitable[tuple[int, str, str]]:
        pass


async def resolve_daemon_workspace_root(
    *,
    runner: DaemonCommandRunner,
    workspace_volume: str,
) -> Path | None:
    """Read the selected daemon's workspace mountpoint without worker lookup.

    The daemon owns this path; resolving it through worker symlinks can name
    a different directory, including macOS's local /var to /private/var link.
    """

    mode = os.getenv("WORKFLOW_DOCKER_DAEMON_MODE", "").strip().lower()
    if not mode:
        daemon_root = os.getenv("WORKFLOW_WORKSPACE_DAEMON_ROOT", "").strip()
        mode = "remote" if daemon_root else "local"
    if mode == "local":
        return None
    if mode != "remote" or not _SAFE_VOLUME.fullmatch(workspace_volume):
        raise HarnessPlatformError(
            "Docker daemon workspace mapping is unavailable or unsafe",
            code=HarnessPlatformFailure.OMNIGENT_HOST_LAUNCH_FAILED,
        )
    code, stdout, _stderr = await runner(
        ["docker", "volume", "inspect", "--format", "{{.Mountpoint}}", workspace_volume]
    )
    mountpoint = stdout.strip() if code == 0 else ""
    if not mountpoint or not Path(mountpoint).is_absolute():
        raise HarnessPlatformError(
            "agent workspace volume mountpoint is unavailable from the Docker daemon",
            code=HarnessPlatformFailure.OMNIGENT_HOST_LAUNCH_FAILED,
        )
    return Path(mountpoint)


def resolve_daemon_attachment_source(
    *,
    workspace_volume: str,
    path: Path,
) -> dict[str, Any]:
    """Return the mount authority the selected Docker daemon can resolve.

    ``local``: the daemon shares the worker filesystem, so the worker path is
    already a valid bind source.

    ``remote``: the daemon does not share the worker filesystem, so the
    attachment names the workspace volume plus the subpath inside it and lets
    Docker resolve the volume. A bind source derived from the volume
    mountpoint the daemon reports is not resolvable on every supported daemon
    (Docker Desktop serves volumes from a store host bind paths cannot reach),
    and Docker creates a missing bind source as an empty directory instead of
    refusing it, so the container would mount an empty projection that still
    passes a directory-level check.

    When ``WORKFLOW_DOCKER_DAEMON_MODE`` is unset, remote mode is inferred
    from a configured ``WORKFLOW_WORKSPACE_DAEMON_ROOT``, matching
    ``resolve_workspace_backend()`` and ``daemon_visible_workspace_path()``.
    """

    mode = os.getenv("WORKFLOW_DOCKER_DAEMON_MODE", "").strip().lower()
    if not mode:
        daemon_root = os.getenv("WORKFLOW_WORKSPACE_DAEMON_ROOT", "").strip()
        mode = "remote" if daemon_root else "local"
    root = Path(os.getenv("WORKFLOW_WORKSPACE_ROOT") or "/work/agent_jobs")
    if reserved_workspace_path(path, root):
        raise HarnessPlatformError(
            "worker reference storage is not an attachment",
            code=HarnessPlatformFailure.OMNIGENT_HOST_LAUNCH_FAILED,
        )
    if mode == "local":
        return {"kind": "bind", "sourceRef": str(Path(path).resolve())}
    if mode != "remote" or not _SAFE_VOLUME.fullmatch(workspace_volume):
        raise HarnessPlatformError(
            "Docker daemon workspace mapping is unavailable or unsafe",
            code=HarnessPlatformFailure.OMNIGENT_HOST_LAUNCH_FAILED,
        )
    try:
        subpath = workspace_volume_subpath(Path(path))
    except WorkspaceLocatorResolutionError as exc:
        raise HarnessPlatformError(
            str(exc),
            code=HarnessPlatformFailure.OMNIGENT_HOST_LAUNCH_FAILED,
        ) from exc
    return {
        "kind": "volume",
        "sourceRef": workspace_volume,
        "subPath": subpath,
    }


def normalize_github_clone_source(
    repo_ref: str, *, endpoint: str = "https://github.com"
) -> str | None:
    """Return an HTTPS clone URL for owner/repo or GitHub remote forms."""
    return normalize_github_repository_remote(repo_ref, endpoint=endpoint)


class OmnigentWorkspaceMaterializer:
    def __init__(
        self,
        *,
        command_runner: DaemonCommandRunner,
        workspace_root: str | Path | None = None,
        workspace_volume: str | None = None,
        artifact_service: Any | None = None,
        remediation_artifact_service: Any | None = None,
        repository_credential_service: Any | None = None,
    ) -> None:
        self._runner = command_runner
        self._root = Path(
            workspace_root
            or os.environ.get("WORKFLOW_WORKSPACE_ROOT", "/work/agent_jobs")
        ).resolve()
        self._workspace_volume = str(
            workspace_volume
            or os.getenv("MOONMIND_AGENT_WORKSPACES_VOLUME_NAME")
            or "agent_workspaces"
        ).strip()
        self._artifact_projector = WorkspaceArtifactProjector(artifact_service)
        self._remediation_artifacts = remediation_artifact_service or artifact_service
        self._repository_credentials = repository_credential_service

    async def materialize(
        self,
        request: AgentExecutionRequest,
        *,
        mutation: str = "allowed",
        runtime_uid: int = 1000,
        runtime_gid: int = 1000,
        plan: Any | None = None,
        repository_owner_ref: str | None = None,
        authority_sink: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    ) -> dict[str, Any]:
        # Checkpoints and fresh clones use private import staging. Hold the
        # sandbox owner fence so siblings cannot reclaim active staging or
        # mistake a partial checkout for a prepared workspace.
        spec = (
            request.workspace_spec if isinstance(request.workspace_spec, dict) else {}
        )
        identity = getattr(request, "step_execution", None)
        fenced = False
        if plan is not None and spec.get("workspaceLocator"):
            try:
                source = compile_workspace_source(
                    spec,
                    workflow_id=getattr(identity, "workflow_id", ""),
                    step_execution_id=getattr(identity, "step_execution_id", ""),
                    runtime="omnigent",
                )
                fenced = (
                    bool(
                        getattr(getattr(plan, "payload", None), "resolvedTools", {}).get(
                            "initialRepositorySource"
                        )
                    )
                    or source.kind == "checkpoint"
                    or (
                        getattr(request, "remediation_workspace", None) is None
                        and _requires_repository_clone(source)
                    )
                )
            except WorkspaceSourceError:
                # The normal materializer supplies the public failure envelope.
                pass
        arguments = dict(
            mutation=mutation,
            runtime_uid=runtime_uid,
            runtime_gid=runtime_gid,
            plan=plan,
            repository_owner_ref=repository_owner_ref,
            authority_sink=authority_sink,
        )
        try:
            if fenced:
                # Reject invalid saved authority before even preparing the
                # owner-record directory. Revalidate again under the fence;
                # this early read is not cached authority for mutation.
                await self._read_step_input_checkpoint(source, request, plan)
                try:
                    locator = SandboxWorkspaceLocator.model_validate(spec["workspaceLocator"])
                except ValueError as exc:
                    raise HarnessPlatformError(
                        "sandbox workspace locator is invalid",
                        code=HarnessPlatformFailure.OMNIGENT_HOST_LAUNCH_FAILED,
                    ) from exc
                store = SandboxWorkspaceRecordStore(self._root)
                try:
                    async with store.materialization_locked(locator.workspace_id):
                        return await self._materialize(
                            request, **arguments, workspace_fenced=True
                        )
                except WorkspaceLocatorResolutionError as exc:
                    raise HarnessPlatformError(
                        f"sandbox workspace locator cannot be verified: {exc}",
                        code=HarnessPlatformFailure.OMNIGENT_HOST_LAUNCH_FAILED,
                    ) from exc
            return await self._materialize(request, **arguments)
        except WorkspaceArtifactProjectionError as exc:
            raise HarnessPlatformError(str(exc), code=exc.code) from exc

    async def _handoff_restored_workspace(self, spec, runtime_uid, runtime_gid):
        locator = spec["workspaceLocator"]
        owned_path = (
            self._root
            / "temporal_sandbox"
            / locator["workspaceId"]
            / locator["relativePath"]
        )
        try:
            # Canonical cold restore creates a worker-owned staging tree.
            # Transfer the root, Git directories and saved content through
            # the existing descriptor-safe owner before input reuse.
            # Use the original locator so a link cannot redirect chown.
            await _chown_restored_workspace(owned_path, runtime_uid, runtime_gid)
        except OSError as exc:
            raise HarnessPlatformError(
                "restored workspace ownership handoff failed",
                code=HarnessPlatformFailure.OMNIGENT_HOST_LAUNCH_FAILED,
            ) from exc

    async def _materialize(
        self,
        request: AgentExecutionRequest,
        *,
        mutation: str = "allowed",
        runtime_uid: int = 1000,
        runtime_gid: int = 1000,
        plan: Any | None = None,
        repository_owner_ref: str | None = None,
        authority_sink: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
        workspace_fenced: bool = False,
    ) -> dict[str, Any]:
        if mutation not in {"allowed", "read_only", "checkpoint_branch"}:
            raise HarnessPlatformError(
                "workspace mutation policy is unsupported",
                code=HarnessPlatformFailure.OMNIGENT_HOST_LAUNCH_FAILED,
            )
        if not isinstance(runtime_uid, int) or not isinstance(runtime_gid, int):
            raise HarnessPlatformError(
                "workspace runtime identity is invalid",
                code=HarnessPlatformFailure.OMNIGENT_HOST_LAUNCH_FAILED,
            )
        if runtime_uid < 0 or runtime_gid < 0:
            raise HarnessPlatformError(
                "workspace runtime identity is invalid",
                code=HarnessPlatformFailure.OMNIGENT_HOST_LAUNCH_FAILED,
            )
        spec = (
            request.workspace_spec if isinstance(request.workspace_spec, dict) else {}
        )
        step_execution = getattr(request, "step_execution", None)
        owner_workflow_id = str(
            getattr(step_execution, "workflow_id", None)
            or getattr(request, "correlation_id", "")
        ).strip()
        owner_step_execution_id = str(
            getattr(step_execution, "step_execution_id", None)
            or getattr(request, "idempotency_key", "")
        ).strip()
        # Every path validates its source aliases before reading artifacts or
        # transferring workspace ownership.
        try:
            source = compile_workspace_source(
                spec, workflow_id=owner_workflow_id,
                step_execution_id=owner_step_execution_id, runtime="omnigent",
            )
            # Generic API compilation preserves unsupported legacy pins for
            # their native owner; the shared host must not silently ignore one.
            repository_workspace_commit_sha(spec)
            check_source_backend_supported(
                source.kind, resolve_workspace_backend(),
                grant_mode=(source.existing_grant.mode if source.existing_grant else None),
            )
            if getattr(request, "remediation_workspace", None) is not None and source.existing_grant:
                raise WorkspaceSourceError(
                    "WORKSPACE_SOURCE_CONFLICT",
                    "remediation authority cannot replace an existing-workspace grant",
                )
        except WorkspaceSourceError as exc:
            raise HarnessPlatformError(
                str(exc), code=HarnessPlatformFailure.OMNIGENT_HOST_LAUNCH_FAILED,
            ) from exc
        checkpoint = await self._read_step_input_checkpoint(source, request, plan)
        remediation_resolution = await self._resolve_remediation_workspace(
            request, plan=plan, workflow_id=owner_workflow_id,
            step_execution_id=owner_step_execution_id, mutation=mutation,
        )
        record_store: SandboxWorkspaceRecordStore | None = None
        workspace_id: str | None = None
        if remediation_resolution is not None:
            candidate = Path(remediation_resolution["workspacePath"]).resolve()
            record_store = SandboxWorkspaceRecordStore(self._root)
            workspace_id = remediation_resolution["workspaceLocator"]["workspaceId"]
        else:
            candidate, record_store, workspace_id = (
                await self._resolve_source_directory(
                    source,
                    spec=spec,
                    owner_workflow_id=owner_workflow_id,
                    owner_step_execution_id=owner_step_execution_id,
                    runtime_uid=runtime_uid,
                    runtime_gid=runtime_gid,
                    request=request,
                    plan=plan,
                    repository_owner_ref=repository_owner_ref
                    or request.idempotency_key,
                    authority_sink=authority_sink,
                    defer_restore=checkpoint is not None,
                    workspace_fenced=workspace_fenced,
                )
            )
        if (candidate == self._root or not candidate.is_relative_to(self._root)
                or reserved_workspace_path(candidate, self._root)):
            raise HarnessPlatformError(
                "workspace attachment escapes the configured workspace root",
                code=HarnessPlatformFailure.OMNIGENT_HOST_LAUNCH_FAILED,
            )
        if candidate.is_symlink() or (not candidate.is_dir() and (checkpoint is None or candidate.exists())):
            raise HarnessPlatformError(
                "authoritative workspace is unavailable or unsafe",
                code=HarnessPlatformFailure.OMNIGENT_HOST_LAUNCH_FAILED,
            )
        fingerprint = source.readiness_fingerprint(
            target_owner_workflow_id=owner_workflow_id,
            attempt_id=owner_step_execution_id,
        )
        if (
            isinstance(checkpoint, dict)
            and checkpoint.get("kind") == "initial_repository_source"
        ):
            fingerprint["initialRepositorySource"] = dict(
                plan.payload.resolvedTools["initialRepositorySource"]
            )
        parameters = request.parameters if isinstance(request.parameters, dict) else {}
        # These are existing execution-contract fields, including persisted
        # requests whose workflow patch did not also copy them into inputRefs.
        # They declare data inputs; the host never interprets verifier semantics.
        named_refs = {
            path_key: str(parameters[ref_key]).strip()
            for path_key, ref_key in (
                ("gateResultPath", "gateResultRef"),
                ("remainingWorkPath", "remainingWorkRef"),
            )
            if parameters.get(ref_key)
        }
        attachment_refs = getattr(request, "input_refs", ())
        if not isinstance(attachment_refs, (list, tuple)):
            attachment_refs = ()
        attachment_refs = tuple(dict.fromkeys((*attachment_refs, *named_refs.values())))
        from moonmind.workflows.temporal.step_evidence import (
            step_evidence_projection_options,
        )

        evidence_options = step_evidence_projection_options(parameters)
        if evidence_options:
            evidence_options["mandatory_refs"] = [
                *evidence_options["mandatory_refs"],
                *named_refs.values(),
            ]
        input_projection = None
        input_record = None
        if (
            checkpoint is not None
            and record_store is not None
            and workspace_id is not None
        ):
            previous = record_store.read_readiness(workspace_id)
            legacy_ready = bool(
                previous
                and previous.get("version") == "ready-v1"
                and record_store.is_ready(workspace_id, fingerprint)
            )
            # Completed legacy candidates can contain later agent work; retain
            # their established ready behavior rather than demanding evidence
            # their historical producer never wrote.
            if not legacy_ready:
                input_projection = (
                    await self._artifact_projector.prepare_input_projection(
                        restore_refs=tuple(spec.get("restoreInputRefs") or ()),
                        attachment_refs=attachment_refs,
                        named_refs=named_refs,
                        **evidence_options,
                        workflow_id=owner_workflow_id,
                        runtime_uid=runtime_uid,
                        runtime_gid=runtime_gid,
                        retained=(
                            previous.get("inputProjection")
                            if previous and previous.get("version") == "ready-v2"
                            else None
                        ),
                    )
                )
                input_record = record_store.bind_input_projection(
                    workspace_id,
                    fingerprint,
                    input_projection,
                )
                fingerprint = input_record["fingerprint"]
                try:
                    candidate.lstat()
                except FileNotFoundError:
                    if input_record["phase"] == "ready":
                        # Whole-directory loss starts strict reconstruction of
                        # this same bound generation. Publish the incomplete
                        # phase before restoration can recreate the directory.
                        input_record = record_store.restart_input_projection(
                            workspace_id, fingerprint
                        )
        materialization_complete = bool(
            record_store is not None
            and workspace_id is not None
            and candidate.is_dir()
            and record_store.is_ready(workspace_id, fingerprint)
            # A recreated base is not the previously projected attempt save,
            # even when its old readiness marker survived the host loss.
            and (
                remediation_resolution is None
                or remediation_resolution.get("reusedAttempt")
            )
        )
        if (
            source.kind == "repository"
            and source.repository_commit_sha
            and not materialization_complete
            and checkpoint is None
        ):
            # An existing directory may be an interrupted clone, not a verified
            # pinned source. Never reset it: reject a wrong HEAD before readiness.
            # Completed candidates may contain later work and must retain it.
            await self._verify_initial_repository_pin(
                candidate, source.repository_commit_sha,
                runtime_uid=runtime_uid, runtime_gid=runtime_gid,
            )
        attachment_evidence = []
        if not materialization_complete:
            # A retry reconciles the same generation; changed inputs are an
            # explicit new import that is fully re-admitted, staged, and
            # verified before the ready generation is replaced. A previous
            # ready marker never authorizes changed inputs.
            restore_refs = spec.get("restoreInputRefs")
            if not isinstance(restore_refs, (list, tuple)):
                restore_refs = ()
            checkpoint_ref = source.checkpoint_ref or source.artifact_ref
            try:
                baseline_input_paths = frozenset()
                if checkpoint is not None:
                    baseline_input_paths = await self._restore_step_input_checkpoint(
                        checkpoint,
                        source,
                        request,
                        plan,
                        remediation_resolution,
                        input_projection=input_projection,
                        allow_projected_outputs=bool(
                            input_record
                            and input_record["phase"] in {"projecting", "ready"}
                        ),
                    )
                    # Baseline inputs can be reused without rewriting bytes.
                    # Complete the existing ownership handoff first so both
                    # cold baseline leaves and warm additions have the same
                    # runtime identity when the projector verifies them.
                    await self._handoff_restored_workspace(
                        spec, runtime_uid, runtime_gid
                    )
                    checkpoint_ref = None
                    if (
                        input_record is not None
                        and input_record["phase"] == "restoring"
                    ):
                        record_store.advance_input_projection(
                            workspace_id,
                            fingerprint,
                            "projecting",
                        )
                if input_projection is not None:
                    projection = await self._artifact_projector.project_bound_inputs(
                        candidate,
                        projection=input_projection,
                        baseline_paths=baseline_input_paths,
                        workflow_id=owner_workflow_id,
                        runtime_uid=runtime_uid,
                        runtime_gid=runtime_gid,
                    )
                else:
                    projection = await self._artifact_projector.project(
                        candidate,
                        checkpoint_ref=checkpoint_ref,
                        checkpoint_digest=source.artifact_digest,
                        checkpoint_contract=source.restore_contract,
                        restore_refs=tuple(str(ref) for ref in restore_refs),
                        attachment_refs=tuple(str(ref) for ref in attachment_refs),
                        **evidence_options,
                        workflow_id=owner_workflow_id,
                        runtime_uid=runtime_uid,
                        runtime_gid=runtime_gid,
                        strict_admission=not source.historical
                        and source.kind in {"artifact", "checkpoint"},
                        overlay_policy=source.overlay_policy,
                    )
                attachment_evidence = projection.get("attachments", [])
            except WorkspaceArtifactProjectionError as exc:
                raise HarnessPlatformError(str(exc), code=exc.code) from exc
        elif input_projection is not None:
            # Generation/authority checks above run even after readiness. The
            # selected read-only inputs are immutable; do not restore later
            # repository edits or silently select a new optional subset.
            projection = await self._artifact_projector.project_bound_inputs(
                candidate,
                projection=input_projection,
                verify_only=True,
                workflow_id=owner_workflow_id,
                runtime_uid=runtime_uid,
                runtime_gid=runtime_gid,
            )
            attachment_evidence = projection["attachments"]
        elif attachment_refs:
            # A ready repository is not evidence that current inputs exist or
            # remain admitted. Re-project only attachments, preserving candidate edits.
            try:
                attachment_evidence = await self._artifact_projector.project_attachments(
                    candidate,
                    refs=attachment_refs,
                    **evidence_options,
                    workflow_id=owner_workflow_id,
                    runtime_uid=runtime_uid,
                    runtime_gid=runtime_gid,
                )
            except WorkspaceArtifactProjectionError as exc:
                raise HarnessPlatformError(str(exc), code=exc.code) from exc
        paths_by_ref = {item["ref"]: item["path"] for item in attachment_evidence}
        named_paths = {name: paths_by_ref[ref] for name, ref in named_refs.items()}
        # Ordinary inputs (for example the original issue brief/objective) are
        # admitted and projected by the same owner as verifier evidence. Expose
        # their existing paths to the first-message consumer even when explicit
        # repair instructions replace the default task prompt.
        named_paths.update(
            {
                f"inputPath{index}": paths_by_ref[ref]
                for index, ref in enumerate(attachment_refs, start=1)
                if ref not in named_refs.values() and ref in paths_by_ref
            }
        )
        if remediation_resolution is not None or (
            checkpoint is not None and materialization_complete
        ):
            await self._handoff_restored_workspace(spec, runtime_uid, runtime_gid)
        if not materialization_complete:
            if checkpoint is not None and (
                parameters.get("checkpointRestore", {}).get("mode") == "branch"
            ):
                # The restored Git tree must belong to the runtime UID before
                # its existing branch owner writes .git. Preserve the index and
                # working tree while assigning this fresh branch its own name.
                await self._prepare_target_branch(
                    candidate,
                    target_branch=str(spec.get("targetBranch") or ""),
                    runtime_uid=runtime_uid,
                    runtime_gid=runtime_gid,
                    allow_initialization=True,
                )
            if record_store is not None and workspace_id is not None:
                record_store.mark_ready(workspace_id, fingerprint)
        # Clone-time commit identity does not survive workspace reconciliation:
        # retries reuse the attempt workspace so no clone runs, an
        # authoritative restore replaces ``.git/config``, and an additive
        # restore can overwrite it with the imported config. Reapply the
        # resolved identity to the final writable Git workspace without
        # discarding the preserved work. Read-only mounts never commit, so
        # they keep whatever the source carried.
        writable = mutation != "read_only" and not (
            source.kind == "existing_workspace"
            and source.existing_grant is not None
            and source.existing_grant.mode == "read_only"
        )
        if writable:
            if record_store is not None and workspace_id is not None:
                fence = (
                    nullcontext()
                    if workspace_fenced
                    else record_store.claims_locked(workspace_id)
                )
                with fence:
                    record_store.invalidate_saved(workspace_id)
            ensure_workspace_git_identity(
                candidate,
                runtime_uid=runtime_uid,
                runtime_gid=runtime_gid,
                identity=await resolve_execution_git_identity(request.parameters or {}),
            )
        # An advanced selected directory is never permission for an arbitrary
        # host mount: the qualified locator/daemon mapping below is the only
        # path from a worker path to a daemon-resolvable mount authority.
        try:
            daemon_source = resolve_daemon_attachment_source(
                workspace_volume=self._workspace_volume,
                path=candidate,
            )
        except HarnessPlatformError:
            raise
        except Exception as exc:
            raise HarnessPlatformError(
                "workspace cannot be translated to the selected Docker daemon",
                code=HarnessPlatformFailure.OMNIGENT_HOST_LAUNCH_FAILED,
            ) from exc
        access_mode = "read-only" if mutation == "read_only" else "read-write"
        if source.kind == "existing_workspace" and source.existing_grant is not None:
            if source.existing_grant.mode == "read_only":
                access_mode = "read-only"
            elif mutation == "read_only":
                pass
        return {
            **daemon_source,
            "targetPath": "/workspaces/run",
            "accessMode": access_mode,
            "cleanupRef": None,
            **({"materializedInputPaths": named_paths} if named_paths else {}),
            **({"remediationResolution": {
                key: remediation_resolution.get(key)
                for key in ("workspaceState", "restoreEvidenceRef")
            }} if remediation_resolution is not None else {}),
        }

    async def _read_step_input_checkpoint(self, source, request, plan):
        """Recognize complete Git saves without reinterpreting archive aliases."""
        from moonmind.schemas.checkpoint_restore_models import CheckpointRestoreError
        from moonmind.schemas.temporal_models import (
            STEP_EXECUTION_CHECKPOINT_CONTENT_TYPE,
            StepExecutionCheckpointModel,
        )
        from moonmind.workflows.skills.run_projection import (
            step_execution_artifact_access,
        )

        initial = (
            getattr(getattr(plan, "payload", None), "resolvedTools", {}).get(
                "initialRepositorySource"
            )
            if plan is not None
            else None
        )
        if initial is not None and source.kind == "repository":
            from moonmind.workflows.temporal.runtime.initial_repository_source import (
                intent_digest,
                read_initial_source,
                source_intent,
            )

            intent = source_intent(request, bind_target_branch=True)
            expected = initial.get("sourceIntentDigest")
            if intent is None:
                raise ValueError("initial source differs from the admitted launch intent")
            target_branch = intent.get("targetBranch")
            legacy_pin = None
            if expected != intent_digest(intent):
                # Older accepted receipts did not bind a target branch. Their
                # original digest can only authorize the original checkout.
                if not target_branch or expected != intent_digest(
                    {key: value for key, value in intent.items() if key != "targetBranch"}
                ):
                    raise ValueError("initial source differs from the admitted launch intent")
                legacy_pin = intent.get("commitSha")
                target_branch = None
            access = await step_execution_artifact_access(request)
            descriptor = await read_initial_source(
                self._remediation_artifacts, initial, access=access
            )
            # The original markerless exporter could accept a same-tip pin
            # and restore its source branch. Keep that recorded behavior;
            # a newer detached receipt cannot authorize a late target branch.
            if legacy_pin and (
                descriptor["workspace"].get("baseCommit") != legacy_pin
                or any(key in descriptor for key in ("selectedBranch", "targetBranch", "checkoutPin"))
            ):
                raise ValueError("initial source differs from the admitted launch intent")
            checkout_pin = intent.get("commitSha") if target_branch else None
            if (
                descriptor.get("targetBranch") != target_branch
                or ("targetBranch" in descriptor) != (target_branch is not None)
                or descriptor.get("checkoutPin") != checkout_pin
                or ("checkoutPin" in descriptor) != (checkout_pin is not None)
                or (checkout_pin and (
                    descriptor["workspace"].get("baseCommit") != checkout_pin
                    or descriptor.get("selectedBranch") != intent["branch"]
                ))
            ):
                raise ValueError("initial source checkout differs from admitted intent")
            if (
                descriptor["source"].get("workflowId"),
                descriptor["source"].get("runId"),
            ) != (request.step_execution.workflow_id, request.step_execution.run_id):
                raise ValueError("initial source belongs to another workflow run")
            return descriptor
        metadata = getattr(self._remediation_artifacts, "get_metadata", None)
        identity = getattr(request, "step_execution", None)
        if source.kind != "checkpoint" or metadata is None or identity is None or plan is None:
            return None
        artifact_id = source.checkpoint_ref.removeprefix("artifact:").removeprefix("//")
        access = await step_execution_artifact_access(request)
        record, *_ = await metadata(artifact_id=artifact_id, access=access)
        if getattr(record, "content_type", None) != STEP_EXECUTION_CHECKPOINT_CONTENT_TYPE:
            return None
        if not isinstance(record.size_bytes, int) or not 0 < record.size_bytes <= 4 * 1024 * 1024:
            raise CheckpointRestoreError("CHECKPOINT_MANIFEST_CORRUPTED", "checkpoint descriptor exceeds its bound")
        _, payload = await self._remediation_artifacts.read(artifact_id=artifact_id, access=access)
        if source.artifact_digest and "sha256:" + hashlib.sha256(payload).hexdigest() != source.artifact_digest:
            raise CheckpointRestoreError(
                "CHECKPOINT_MANIFEST_CORRUPTED", "checkpoint descriptor digest differs"
            )
        checkpoint = StepExecutionCheckpointModel.model_validate_json(payload)

        def same_ref(ref):
            return ref.removeprefix("artifact:").removeprefix("//")

        context = identity.runtime_session_context
        source_step = f"{checkpoint.source.workflow_id}:{checkpoint.source.run_id}:{checkpoint.source.logical_step_id}:execution:{checkpoint.source.execution_ordinal}"
        branch_restore = False
        recovery = request.checkpoint_recovery
        restore = (request.parameters or {}).get("checkpointRestore", {})
        if isinstance(restore, dict) and restore.get("mode") == "branch":
            from moonmind.omnigent.checkpoints import OmnigentCheckpointIdentity

            saved_authority = OmnigentCheckpointIdentity.model_validate(
                (recovery or {}).get("omnigentCheckpoint")
            )
            # Only the exact descriptor admitted by the branch owner may cross
            # workflow boundaries. A branch flag or an arbitrary input ref does
            # not waive source identity, recorded plan or byte integrity.
            # Runtime model/Skill binding may derive a destination plan. The
            # producer's frozen source selection remains restoration authority;
            # dispatch verified it against the original request before binding.
            branch_restore = bool(
                identity.reason == "checkpoint_branch"
                and identity.branch is not None
                and identity.runtime_context_policy == "fresh_agent_run"
                and recovery.get("recoveryAction") == "branch_required"
                and saved_authority.validation.valid
                and saved_authority.validation.branch_creation_available
                and same_ref(saved_authority.workspace_checkpoint_ref)
                == same_ref(source.checkpoint_ref)
                and saved_authority.workspace_checkpoint_digest
                == "sha256:" + hashlib.sha256(payload).hexdigest()
                and (
                    saved_authority.workflow_id,
                    saved_authority.run_id,
                    saved_authority.logical_step_id,
                    saved_authority.attempt_ordinal,
                )
                == (
                    checkpoint.source.workflow_id,
                    checkpoint.source.run_id,
                    checkpoint.source.logical_step_id,
                    checkpoint.source.execution_ordinal,
                )
                and saved_authority.step_execution_id == source_step
                and saved_authority.boundary == checkpoint.boundary
                and (
                    saved_authority.execution_plan_ref is None
                    or saved_authority.execution_plan_ref
                    == identity.runtime_selection.get("executionPlanRef")
                )
            )
            if not branch_restore:
                raise CheckpointRestoreError(
                    "CHECKPOINT_SOURCE_IDENTITY_MISMATCH",
                    "saved workspace differs from the admitted checkpoint branch",
                )
        if (
            (
                checkpoint.source.workflow_id != identity.workflow_id
                and not branch_restore
            )
            or checkpoint.boundary not in {"after_execution", "after_gate", "before_publication"}
            or context is not None
            and context.step_execution_id != source_step
        ):
            raise CheckpointRestoreError(
                "CHECKPOINT_SOURCE_IDENTITY_MISMATCH",
                "saved step input differs from the admitted execution context",
            )
        authority = plan.payload.authority
        if same_ref(checkpoint.task_input_snapshot_ref) != same_ref(
            authority.taskInputSnapshotRef
        ):
            # The product snapshot wraps a scheduled/authored workflow input;
            # canonical Step checkpoints name that inner input. Resolve the
            # immutable, digest-verified link rather than current metadata or
            # treating the two different artifact identities as interchangeable.
            from moonmind.omnigent.bridge_artifacts import (
                read_frozen_task_input_snapshot,
            )

            digest = getattr(authority, "taskInputSnapshotDigest", None)
            if not digest:
                raise CheckpointRestoreError(
                    "CHECKPOINT_SOURCE_IDENTITY_MISMATCH",
                    "admitted input snapshot has no digest",
                )
            frozen = await read_frozen_task_input_snapshot(
                self._remediation_artifacts,
                snapshot_ref=authority.taskInputSnapshotRef,
                snapshot_digest=digest,
                access=access,
            )
            origin = frozen.get("source") if isinstance(frozen, dict) else None
            if (
                isinstance(origin, dict)
                and origin.get("kind") == "schedule"
                and not str(origin.get("definitionId") or "").strip()
            ):
                raise CheckpointRestoreError(
                    "CHECKPOINT_SOURCE_IDENTITY_MISMATCH",
                    "schedule snapshot lacks definition authority",
                )
            target = (
                frozen.get("target" if origin.get("kind") == "schedule" else "draft")
                if isinstance(origin, dict)
                else None
            )
            workflow_input = (
                target.get("inputArtifactRef") if isinstance(target, dict) else None
            )
            # Inline workflow input lives in this admitted snapshot rather than
            # a separate artifact. Its checkpoint URI names the producer run,
            # which remains the input owner after a failed-step reset.
            inline_input = (
                isinstance(origin, dict)
                and origin.get("kind") in {"create", "schedule"}
                and isinstance(target, dict)
                and workflow_input is None
                and checkpoint.task_input_snapshot_ref
                == (
                    f"temporal://{checkpoint.source.workflow_id}/"
                    f"{checkpoint.source.run_id}/task-input"
                )
            )
            if not inline_input and (
                not isinstance(workflow_input, str)
                or same_ref(workflow_input)
                != same_ref(checkpoint.task_input_snapshot_ref)
            ):
                raise CheckpointRestoreError(
                    "CHECKPOINT_SOURCE_IDENTITY_MISMATCH",
                    "saved step input is not bound by the admitted snapshot",
                )
        return checkpoint

    async def _restore_step_input_checkpoint(
        self,
        checkpoint,
        source,
        request,
        plan,
        remediation,
        *,
        input_projection=None,
        allow_projected_outputs=False,
    ):
        """Use the checkpoint owner's Git/history/index restore, not tar overlay."""
        if (
            isinstance(checkpoint, dict)
            and checkpoint.get("kind") == "initial_repository_source"
        ):
            return await self._restore_initial_repository_source(
                checkpoint,
                request,
                plan,
                input_projection=input_projection,
                allow_projected_outputs=allow_projected_outputs,
            )
        from moonmind.omnigent.workspace_intent import authored_repository_source
        from moonmind.schemas.checkpoint_restore_models import CheckpointRestoreError
        from moonmind.workflows.executions.repository_contract import (
            github_repository_name_from_value,
        )
        from moonmind.workflows.skills.run_projection import (
            step_execution_artifact_access,
        )
        from moonmind.workflows.temporal.runtime.checkpoint_restore import (
            ManagedCheckpointRestoreService,
        )

        identity = request.step_execution
        admitted_target_branch = None
        restore = (request.parameters or {}).get("checkpointRestore", {})
        if isinstance(restore, dict) and restore.get("mode") == "branch":
            # _read_step_input_checkpoint verified the branch's source authority.
            # Its destination name belongs to the existing branch identity, not
            # to the reused source plan or a mutable workspace projection.
            branch_name = (identity.branch or {}).get("gitWorkBranch")
            if branch_name:
                if (
                    not isinstance(branch_name, str)
                    or request.workspace_spec.get("targetBranch") != branch_name
                    or any(
                        value not in (None, "", branch_name)
                        for value in (
                            request.parameters.get("targetBranch"),
                            identity.runtime_selection.get("gitWorkBranch"),
                        )
                    )
                ):
                    raise CheckpointRestoreError(
                        "CHECKPOINT_DESTINATION_IDENTITY_MISMATCH",
                        "checkpoint target branch differs from its admitted identity",
                    )
                admitted_target_branch = branch_name
        previous = checkpoint.source.model_dump(by_alias=True, mode="json")
        previous_step = f"{checkpoint.source.workflow_id}:{checkpoint.source.run_id}:{checkpoint.source.logical_step_id}:execution:{checkpoint.source.execution_ordinal}"
        local_initial_source = bool(
            getattr(plan.payload, "resolvedTools", {}).get("initialRepositorySource")
        )
        repository_source = (
            None if local_initial_source else authored_repository_source(request)
        )
        repository = github_repository_name_from_value(repository_source)
        if not local_initial_source and not repository and remediation is not None:
            repository = remediation.get("repository")
        repository_identity = None
        if repository_source and getattr(plan.payload, "resolvedTools", {}).get(
            "repositoryAccess", {}
        ).get("source"):
            if self._repository_credentials is None:
                raise HarnessPlatformError(
                    "checkpoint restore requires its admitted repository identity",
                    code=HarnessPlatformFailure.OMNIGENT_HOST_LAUNCH_FAILED,
                )
            # The snapshot owner verifies endpoint, repository and read authority
            # without acquiring a credential, even for a self-contained save.
            repository_identity = (
                await self._repository_credentials.admitted_repository_identity(
                    plan=plan,
                    request=request,
                    role="source_read",
                    operation="read",
                    repository=repository_source,
                )
            )
            repository = repository_identity.display_name
        # A recreated controller base has its own restore receipt. Bind this
        # hydration to that generation so a previous completed C1 restore is
        # not mistaken for the newly restored C0 directory after worker loss.
        generation = (remediation or {}).get("restoreEvidenceRef") or "step"
        from moonmind.omnigent.repository_sources import (
            anonymous_https_repository_source,
        )
        from moonmind.omnigent.workspace_intent import authored_anonymous_source

        anonymous_remote = (
            anonymous_https_repository_source(repository_identity.canonical_remote or "")
            if repository_identity is not None and authored_anonymous_source(request) else None
        )

        async def admitted_anonymous_read(repository):
            from urllib.parse import urlsplit

            from moonmind.workflows.temporal.runtime.managed_api_key_resolve import (
                AdmittedGitRead,
            )

            if repository != anonymous_remote[0]:
                raise ValueError("restore repository differs from admitted anonymous source")
            acquired = await self._repository_credentials.acquire_repository_use(
                plan=plan, request=request, role="source_read", operation="read",
                repository=repository,
            )
            if acquired is not None:
                acquired.credential.clear()
                raise ValueError("anonymous restore cannot acquire repository credentials")
            return AdmittedGitRead(repository, urlsplit(repository).netloc, None)

        service = ManagedCheckpointRestoreService(
            authority_root=self._root,
            artifact_service=self._remediation_artifacts,
            isolate_git=local_initial_source,
            anonymous_repository_read_resolver=(
                admitted_anonymous_read
                if anonymous_remote
                and repository_identity.endpoint != "https://github.com"
                else None
            ),
        )
        restore_request = {
            "schemaVersion": "v1",
            "recoveryIdentity": {
                "workflowId": identity.workflow_id,
                "runId": identity.run_id,
                "logicalStepId": identity.logical_step_id,
                "executionOrdinal": identity.execution_ordinal,
            },
            "source": {
                **previous,
                "checkpointRef": source.checkpoint_ref,
                "checkpointBoundary": checkpoint.boundary,
                "sourceWorkspaceLocator": {
                    "kind": "sandbox",
                    "relativePath": "repo",
                    "workspaceId": hashlib.sha256(
                        f"{checkpoint.source.workflow_id}:{previous_step}".encode()
                    ).hexdigest()[:24],
                },
            },
            "checkpoint": checkpoint.workspace.model_dump(
                by_alias=True,
                include={
                    "kind",
                    "base_commit",
                    "archive_ref",
                    "archive_digest",
                    "manifest_ref",
                    "manifest_digest",
                },
            ),
            "destination": {
                **request.workspace_spec["workspaceLocator"],
                "stepExecutionId": identity.step_execution_id,
                "repository": repository or None,
                **(
                    {
                        "repositoryIdentity": repository_identity.model_dump(
                            by_alias=True, mode="json"
                        )
                    }
                    if repository_identity is not None
                    else {}
                ),
            },
            "workspacePolicy": "restore_step_input",
            "resumePhase": "rerun_failed_step",
            "capabilitySetVersion": "omnigent-plan/v1",
            "capabilityDigest": "sha256:" + plan.planRef.rsplit(":", 1)[-1],
            "idempotencyKey": f"{request.idempotency_key}:restore-step-input:{source.checkpoint_ref}:{generation}",
        }
        access = await step_execution_artifact_access(request)
        await service.restore(
            restore_request,
            access=access,
            admitted_target_branch=admitted_target_branch,
            **(
                {"admitted_projection": input_projection}
                if allow_projected_outputs
                else {}
            ),
        )
        if input_projection is not None:
            return await service.validate_input_projection(
                restore_request,
                access=access,
                admitted_projection=input_projection,
            )
        return frozenset()

    async def _restore_initial_repository_source(
        self,
        descriptor,
        request,
        plan,
        *,
        input_projection=None,
        allow_projected_outputs=False,
    ):
        from moonmind.workflows.skills.run_projection import (
            step_execution_artifact_access,
        )
        from moonmind.workflows.temporal.runtime.checkpoint_restore import (
            ManagedCheckpointRestoreService,
        )

        identity = request.step_execution
        snapshot = plan.payload.resolvedTools["initialRepositorySource"]
        source = descriptor["source"]
        initial = {
            "schemaVersion": "initial-repository-source/v1",
            "recoveryIdentity": {
                "workflowId": identity.workflow_id,
                "runId": identity.run_id,
                "logicalStepId": identity.logical_step_id,
                "executionOrdinal": identity.execution_ordinal,
            },
            "source": {
                **{
                    key: source[key]
                    for key in (
                        "workflowId",
                        "runId",
                        "logicalStepId",
                        "executionOrdinal",
                    )
                },
                "initialSourceRef": snapshot["artifactRef"],
                "initialSourceDigest": snapshot["contentDigest"],
                "sourceWorkspaceLocator": {
                    "kind": "sandbox",
                    "workspaceId": source["workspaceId"],
                    "relativePath": "repo",
                },
            },
            "checkpoint": descriptor["workspace"],
            "destination": {
                **request.workspace_spec["workspaceLocator"],
                "stepExecutionId": identity.step_execution_id,
            },
            "workspacePolicy": "restore_initial_source",
            "resumePhase": "rerun_failed_step",
            "capabilitySetVersion": "omnigent-plan/v1",
            "capabilityDigest": "sha256:" + plan.planRef.rsplit(":", 1)[-1],
            "idempotencyKey": request.idempotency_key
            + ":initial-source:"
            + snapshot["contentDigest"],
        }
        service = ManagedCheckpointRestoreService(
            authority_root=self._root,
            artifact_service=self._remediation_artifacts,
            isolate_git=True,
        )
        access = await step_execution_artifact_access(request)
        await service.restore(
            initial,
            access=access,
            **(
                {"admitted_projection": input_projection}
                if allow_projected_outputs
                else {}
            ),
        )
        if input_projection is not None:
            return await service.validate_input_projection(
                initial, access=access, admitted_projection=input_projection
            )
        return frozenset()

    async def _resolve_remediation_workspace(
        self,
        request: AgentExecutionRequest,
        *,
        plan: Any | None,
        workflow_id: str,
        step_execution_id: str,
        mutation: str,
    ) -> dict[str, Any] | None:
        raw = getattr(request, "remediation_workspace", None)
        if raw is None:
            return None
        from moonmind.omnigent.remediation_workspace import (
            ArtifactRemediationHeadLoader,
            ManagedServiceRemediationRestorer,
            RemediationWorkspaceBinding,
            RemediationWorkspaceError,
            SandboxRemediationWorkspaceOwner,
        )
        from moonmind.workflows.skills.run_projection import (
            step_execution_artifact_access,
        )
        from moonmind.workflows.temporal.runtime.checkpoint_restore import (
            ManagedCheckpointRestoreService,
        )

        binding = RemediationWorkspaceBinding.model_validate(raw)
        identity = request.step_execution
        if (
            request.agent_kind != "external" or request.agent_id != "omnigent"
            or identity is None or binding.workflow_id != workflow_id
            or binding.step_execution_id != step_execution_id
            or binding.run_id != identity.run_id
            or binding.logical_step_id != identity.logical_step_id
        ):
            raise RemediationWorkspaceError("REMEDIATION_WORKSPACE_OWNER_MISMATCH", "binding belongs to a different execution")
        if plan is None or self._remediation_artifacts is None or mutation == "read_only":
            raise RemediationWorkspaceError("REMEDIATION_WORKSPACE_RESTORE_UNAVAILABLE", "shared remediation requires admitted writable workspace authority")
        if request.execution_profile_ref and binding.execution_profile_ref != request.execution_profile_ref:
            raise RemediationWorkspaceError("REMEDIATION_WORKSPACE_PROFILE_MISMATCH", "workspace account differs from the selected Provider Profile")
        locator = request.workspace_spec.get("workspaceLocator")
        if locator is not None and SandboxWorkspaceLocator.model_validate(locator) != binding.destination_workspace_locator:
            raise RemediationWorkspaceError("REMEDIATION_WORKSPACE_OWNER_MISMATCH", "workspace locator differs from the controller destination")
        access = await step_execution_artifact_access(request)
        _record, body = await self._remediation_artifacts.read(
            artifact_id=plan.payload.agentProfileSnapshotRef.removeprefix("artifact:").removeprefix("//"), access=access,
        )
        snapshot = json.loads(body)
        if (
            not isinstance(snapshot, dict)
            or snapshot.get("providerProfileRef") != binding.execution_profile_ref
            or snapshot.get("executionProfileRef") != binding.host_profile_ref
            or plan.payload.launchPolicyRef != binding.launch_policy_ref
        ):
            raise RemediationWorkspaceError("REMEDIATION_WORKSPACE_LAUNCH_MISMATCH", "workspace authority differs from the admitted launch snapshot")
        owner = SandboxRemediationWorkspaceOwner(
            self._root,
            restorer=ManagedServiceRemediationRestorer(
                ManagedCheckpointRestoreService(authority_root=self._root, artifact_service=self._remediation_artifacts),
                access=access,
            ),
            head_loader=ArtifactRemediationHeadLoader(self._remediation_artifacts, workflow_id=workflow_id),
        )
        return await owner.admit_and_resolve(
            binding=binding, workflow_id=workflow_id, step_execution_id=step_execution_id,
        )

    async def _resolve_source_directory(
        self,
        source: CompiledWorkspaceSource,
        *,
        spec: dict[str, Any],
        owner_workflow_id: str,
        owner_step_execution_id: str,
        runtime_uid: int,
        runtime_gid: int,
        request: AgentExecutionRequest,
        plan: Any | None,
        repository_owner_ref: str,
        authority_sink: Callable[[dict[str, Any]], Awaitable[None]] | None,
        defer_restore: bool = False,
        workspace_fenced: bool = False,
    ) -> tuple[Path, SandboxWorkspaceRecordStore | None, str | None]:
        """Resolve the attempt-owned directory for the single compiled source."""

        if source.kind == "existing_workspace":
            return await self._resolve_granted_workspace(
                source,
                target_workflow_id=owner_workflow_id,
                target_step_execution_id=owner_step_execution_id,
            )
        locator = spec.get("workspaceLocator")
        if not isinstance(locator, dict):
            raise HarnessPlatformError(
                "generic Omnigent execution requires an authoritative workspace locator",
                code=HarnessPlatformFailure.OMNIGENT_HOST_LAUNCH_FAILED,
            )
        try:
            sandbox_locator = SandboxWorkspaceLocator.model_validate(locator)
        except ValueError as exc:
            raise HarnessPlatformError(
                "sandbox workspace locator is invalid",
                code=HarnessPlatformFailure.OMNIGENT_HOST_LAUNCH_FAILED,
            ) from exc
        if not owner_workflow_id or not owner_step_execution_id:
            raise HarnessPlatformError(
                "sandbox workspace owner identity is unavailable",
                code=HarnessPlatformFailure.OMNIGENT_HOST_LAUNCH_FAILED,
            )
        if login_mode_enabled():
            await self._verify_human_workspace_owner(owner_workflow_id)
            root = (self._root / "temporal_sandbox").resolve() / sandbox_locator.workspace_id
            if root.is_symlink():
                raise HarnessPlatformError(
                    "workspace owner root is a symbolic link",
                    code=HarnessPlatformFailure.OMNIGENT_HOST_LAUNCH_FAILED,
                )
        expected_workspace_id = hashlib.sha256(
            f"{owner_workflow_id}:{owner_step_execution_id}".encode("utf-8")
        ).hexdigest()[:24]
        owner_record = SandboxWorkspaceRecord(
            workspace_id=sandbox_locator.workspace_id,
            workflow_id=owner_workflow_id,
            step_execution_id=owner_step_execution_id,
            relative_path=sandbox_locator.relative_path,
        )
        record_store = SandboxWorkspaceRecordStore(self._root)
        try:
            candidate = resolve_sandbox_workspace_locator(
                sandbox_locator,
                workspace_root=self._root,
                expected_workspace_id=expected_workspace_id,
                owner_record=owner_record,
                expected_workflow_id=owner_workflow_id,
                expected_step_execution_id=owner_step_execution_id,
                must_exist=False,
            )
            if reserved_workspace_path(candidate, self._root):
                raise ValueError("workspace locator names worker cache storage")
            record_store.ensure(owner_record)
        except Exception as exc:
            raise HarnessPlatformError(
                f"sandbox workspace owner identity cannot be verified: {exc}",
                code=HarnessPlatformFailure.OMNIGENT_HOST_LAUNCH_FAILED,
            ) from exc
        if workspace_fenced:
            cleanup_import_staging(candidate.parent)
        existed = candidate.exists()
        if not existed and defer_restore:
            # The canonical data plane creates and promotes its own staging
            # tree. An empty placeholder would hide a lost destination from
            # its completed-restore reconciliation.
            return candidate, record_store, sandbox_locator.workspace_id
        if not existed:
            if _requires_repository_clone(source):
                # A repository source clones; a content source with an
                # admitted repository base clones that base before the
                # overlay is projected. Self-contained content sources (no
                # base) never clone or reacquire source credentials as a
                # prerequisite for restoring saved work.
                clone_spec = dict(spec)
                if source.kind in {"artifact", "checkpoint"}:
                    clone_spec["repository"] = source.repository_ref
                    clone_spec["branch"] = source.repository_branch
                await self._prepare_sandbox_workspace(
                    candidate,
                    spec=clone_spec,
                    source=source,
                    runtime_uid=runtime_uid,
                    runtime_gid=runtime_gid,
                    request=request,
                    plan=plan,
                    repository_owner_ref=repository_owner_ref,
                    authority_sink=authority_sink,
                )
            else:
                candidate.mkdir(mode=0o700, parents=True, exist_ok=True)
        # The worker can be root while the host runs as the selected UID/GID.
        # Empty projections do not transfer ownership, and restored entries do
        # not include this directory. Reconcile only the admitted root inode on
        # every attempt, preserving existing bytes, modes and child ownership.
        # Use the original locator: resolving it first would hide link aliases.
        owned_path = (
            self._root
            / "temporal_sandbox"
            / sandbox_locator.workspace_id
            / sandbox_locator.relative_path
        )
        try:
            with open_directory(owned_path) as directory_fd:
                current = os.fstat(directory_fd)
                if (current.st_uid, current.st_gid) != (runtime_uid, runtime_gid):
                    os.fchown(directory_fd, runtime_uid, runtime_gid)
        except OSError as exc:
            raise HarnessPlatformError(
                "sandbox workspace ownership handoff failed",
                code=HarnessPlatformFailure.OMNIGENT_HOST_LAUNCH_FAILED,
            ) from exc
        target_branch = str(spec.get("targetBranch") or "").strip()
        if source.kind == "repository" and target_branch and not defer_restore:
            await self._prepare_target_branch(
                candidate, target_branch=target_branch,
                runtime_uid=runtime_uid, runtime_gid=runtime_gid,
                allow_initialization=not existed,
                initial_commit_sha=(source.repository_commit_sha if not existed else None),
            )
        if existed and not workspace_fenced:
            # Reclaim scratch only under the same owner fence as projection.
            async with record_store.materialization_locked(
                sandbox_locator.workspace_id
            ):
                cleanup_import_staging(candidate.parent)
        return candidate, record_store, sandbox_locator.workspace_id

    async def _verify_initial_repository_pin(
        self, candidate: Path, commit_sha: str, *, runtime_uid: int, runtime_gid: int,
    ) -> None:
        # Use the same daemon-visible volume and execution UID as the existing
        # branch owner. The worker is not required to install Git.
        from moonmind.omnigent.host_services.launcher import docker_attachment_mount

        mount = docker_attachment_mount({
            "kind": "volume", "sourceRef": self._workspace_volume,
            "targetPath": "/work", "accessMode": "read-only",
            "subPath": candidate.relative_to(self._root).as_posix(),
        })
        script = (
            'set -eu; test "$(env -i PATH="$PATH" HOME=/nonexistent '
            'GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null '
            'git -C "$1" rev-parse HEAD)" = "$2"'
        )
        argv = [
            "docker", "run", "--rm", "--network", "none", "--read-only",
            "--user", f"{runtime_uid}:{runtime_gid}", "--mount", mount,
            "--entrypoint", "/bin/sh",
            os.getenv("MOONMIND_WORKSPACE_GIT_IMAGE", "alpine/git:v2.43.0"),
            "-ceu", script, "--", "/work", commit_sha,
        ]
        code, _stdout, _stderr = await self._runner(argv)
        if code != 0:
            raise HarnessPlatformError(
                "sandbox repository HEAD does not match the admitted commit",
                code=HarnessPlatformFailure.OMNIGENT_HOST_LAUNCH_FAILED,
            )

    async def _prepare_target_branch(
        self, candidate: Path, *, target_branch: str,
        runtime_uid: int, runtime_gid: int, allow_initialization: bool,
        initial_commit_sha: str | None = None,
    ) -> None:
        argv = build_daemon_workspace_branch_argv(
            volume=self._workspace_volume,
            target_in_volume=candidate.relative_to(self._root).as_posix(),
            target_branch=target_branch, runtime_uid=runtime_uid, runtime_gid=runtime_gid,
            image=os.getenv("MOONMIND_WORKSPACE_GIT_IMAGE", "alpine/git:v2.43.0"),
            allow_initialization=allow_initialization,
            initial_commit_sha=initial_commit_sha,
        )
        code, _stdout, stderr = await self._runner(argv)
        if code != 0:
            detail = (stderr or "").strip()[-300:]
            raise HarnessPlatformError(
                "sandbox target-branch preparation is unconfirmed"
                + (f": {detail}" if detail else ""),
                code=HarnessPlatformFailure.OMNIGENT_HOST_LAUNCH_FAILED,
            )

    @staticmethod
    async def _verify_human_workspace_owner(*workflow_ids: str) -> None:
        try:
            actor = await current_owner_id()
            for workflow_id in workflow_ids:
                if await workflow_owner_id(workflow_id, require_user=True) != actor:
                    raise ValueError("workspace belongs to another owner")
        except Exception as exc:
            raise HarnessPlatformError(
                "workspace human owner cannot be verified",
                code=HarnessPlatformFailure.OMNIGENT_HOST_LAUNCH_FAILED,
            ) from exc

    async def _resolve_granted_workspace(
        self,
        source: CompiledWorkspaceSource,
        *,
        target_workflow_id: str,
        target_step_execution_id: str,
    ) -> tuple[Path, SandboxWorkspaceRecordStore | None, str | None]:
        """Resolve an explicitly granted existing workspace, never a raw path."""

        grant = source.existing_grant
        if grant is None:  # pragma: no cover - compiler guarantees presence
            raise HarnessPlatformError(
                "existing workspace use requires a server-issued grant",
                code=HarnessPlatformFailure.OMNIGENT_HOST_LAUNCH_FAILED,
            )
        record_store = SandboxWorkspaceRecordStore(self._root)
        try:
            record = record_store.load(grant.workspace_id)
        except Exception as exc:
            raise HarnessPlatformError(
                "existing workspace grant cannot be verified",
                code=HarnessPlatformFailure.OMNIGENT_HOST_LAUNCH_FAILED,
            ) from exc
        if record is None:
            raise HarnessPlatformError(
                "existing workspace grant names an unknown workspace",
                code=HarnessPlatformFailure.OMNIGENT_HOST_LAUNCH_FAILED,
            )
        try:
            verify_existing_workspace_grant(
                grant,
                target_workflow_id=target_workflow_id,
                target_step_execution_id=target_step_execution_id,
                record_owner_workflow_id=record.workflow_id,
                record_owner_step_execution_id=record.step_execution_id,
            )
        except WorkspaceSourceError as exc:
            raise HarnessPlatformError(
                str(exc),
                code=HarnessPlatformFailure.OMNIGENT_HOST_LAUNCH_FAILED,
            ) from exc
        if grant.mode == "exclusive" and grant.owner_workflow_id != target_workflow_id:
            raise HarnessPlatformError(
                "existing workspace grant does not permit exclusive use by "
                "another workflow",
                code=HarnessPlatformFailure.OMNIGENT_HOST_LAUNCH_FAILED,
            )
        # A signed grant carries issuance authenticity: authenticate the
        # grant before mutating the ledger. Admitting first would let a
        # forged high-generation HMAC grant poison the recorded generation
        # before the signature check rejects it, failing later legitimate
        # grants as stale. Historical unsigned grants keep the
        # owner/generation/expiry checks above.
        try:
            verify_existing_workspace_grant_signature(
                grant, grantee_workflow_id=target_workflow_id
            )
        except WorkspaceSourceError as exc:
            raise HarnessPlatformError(
                str(exc),
                code=HarnessPlatformFailure.OMNIGENT_HOST_LAUNCH_FAILED,
            ) from exc
        if login_mode_enabled():
            await self._verify_human_workspace_owner(
                record.workflow_id, target_workflow_id
            )
            root = (self._root / "temporal_sandbox").resolve() / grant.workspace_id
            if root.is_symlink():
                raise HarnessPlatformError(
                    "workspace owner root is a symbolic link",
                    code=HarnessPlatformFailure.OMNIGENT_HOST_LAUNCH_FAILED,
                )
        # Stale generations fail before any filesystem use; the ledger lives
        # beside the owner records, never inside a materialized workspace.
        try:
            ExistingWorkspaceGrantLedger(record_store.store_root).admit(grant)
        except WorkspaceSourceError as exc:
            raise HarnessPlatformError(
                str(exc),
                code=HarnessPlatformFailure.OMNIGENT_HOST_LAUNCH_FAILED,
            ) from exc
        # Fence exclusive use: an exclusive claim conflicts with any other
        # active claim, while read-only claims coexist only with read-only
        # claims. Reclaiming the same grant is idempotent for retries.
        try:
            record_store.claim_existing_workspace(
                grant.workspace_id, grant, grantee_workflow_id=target_workflow_id
            )
        except Exception as exc:
            raise HarnessPlatformError(
                f"existing workspace is already granted elsewhere: {exc}",
                code=HarnessPlatformFailure.OMNIGENT_HOST_LAUNCH_FAILED,
            ) from exc
        authority = (self._root / "temporal_sandbox").resolve()
        owned_root = (authority / grant.workspace_id).resolve()
        if owned_root.parent != authority:
            raise HarnessPlatformError(
                "existing workspace grant escapes its authority",
                code=HarnessPlatformFailure.OMNIGENT_HOST_LAUNCH_FAILED,
            )
        # The granted workspace is the recorded owner-relative path, resolved
        # under the same authority as sandbox locators. An advanced selected
        # directory never becomes permission for an arbitrary host mount.
        candidate = (owned_root / record.relative_path).resolve()
        if not candidate.is_relative_to(owned_root):
            raise HarnessPlatformError(
                "existing workspace grant escapes its authority",
                code=HarnessPlatformFailure.OMNIGENT_HOST_LAUNCH_FAILED,
            )
        if not candidate.exists():
            raise HarnessPlatformError(
                "granted existing workspace is unavailable",
                code=HarnessPlatformFailure.OMNIGENT_HOST_LAUNCH_FAILED,
            )
        return candidate, record_store, grant.workspace_id

    async def _prepare_sandbox_workspace(
        self,
        candidate: Path,
        *,
        spec: dict[str, Any],
        source: CompiledWorkspaceSource,
        runtime_uid: int,
        runtime_gid: int,
        request: AgentExecutionRequest,
        plan: Any | None,
        repository_owner_ref: str,
        authority_sink: Callable[[dict[str, Any]], Awaitable[None]] | None,
    ) -> None:
        """Clone the requested (or remote default) branch into a fresh sandbox dir.

        Only a repository source — or a content source with an admitted
        repository base — clones. The directory is created only inside
        the validated root and only for sandbox locators, so an
        operator-authored absolute path can never be materialized implicitly.
        """

        if not _requires_repository_clone(source):
            # Self-contained artifact/checkpoint restores and scratch sources
            # prepare an empty attempt-owned directory with no clone and no
            # source-credential lookup.
            candidate.mkdir(mode=0o700, parents=True, exist_ok=True)
            return

        # An omitted branch clones the remote's advertised default through
        # the same admitted transport instead of assuming a branch name.
        branch = source.repository_branch or ""
        if not source.repository_ref or len(branch) > 400:
            raise HarnessPlatformError(
                "sandbox workspace preparation needs a GitHub repository and safe branch ref",
                code=HarnessPlatformFailure.OMNIGENT_HOST_LAUNCH_FAILED,
            )
        # Raises ValueError if the candidate is outside the validated root.
        candidate.relative_to(self._root)
        if self._repository_credentials is None or plan is None:
            raise HarnessPlatformError(
                "sandbox workspace clone requires admitted repository authority",
                code=HarnessPlatformFailure.OMNIGENT_HOST_LAUNCH_FAILED,
            )
        identity = await self._repository_credentials.admitted_repository_identity(
            plan=plan,
            request=request,
            role="source_read",
            operation="read",
            repository=source.repository_ref,
        )
        from moonmind.omnigent.repository_sources import (
            anonymous_https_repository_source,
        )

        # Identity was verified against the admitted source-read snapshot above.
        # Non-GitHub HTTPS identities can only pass that owner with an anonymous
        # grant. Acquire again before cloning, so no credential route is inferred.
        from moonmind.omnigent.workspace_intent import authored_anonymous_source

        remote = (
            anonymous_https_repository_source(identity.canonical_remote or "")
            if authored_anonymous_source(request) and identity.endpoint != "https://github.com"
            else None
        )
        clone_source = remote[0] if remote else github_clone_source_from_identity(identity)
        acquired = await self._repository_credentials.acquire_repository_use(
            plan=plan,
            request=request,
            role="source_read",
            operation="read",
            repository=clone_source,
            execution_owner=repository_owner_ref,
            authority_sink=authority_sink,
        )
        staging = None
        try:
            candidate.parent.mkdir(parents=True, exist_ok=True)
            staging = Path(tempfile.mkdtemp(prefix=STAGING_PREFIX, dir=candidate.parent))
            # The cache is consulted only after the exact source-read
            # admission and credential acquisition above. A warm clone still
            # uses that credential and the current origin's advertised refs.
            scope = None
            reference_cache = None
            if acquired is not None and os.getenv("MOONMIND_GIT_PACK_REUSE") == "1":
                from moonmind.omnigent.host_services.git_pack_reuse import scoped_pack_key

                try:
                    scope = scoped_pack_key(
                        acquired.binding, await current_owner_id(), clone_source,
                        self._workspace_volume,
                    )
                    reference_cache = GitReferenceCache(self._root)
                except Exception:
                    _LOGGER.info("Workspace reference cache scope unavailable")
            clone_arguments = dict(
                staging=staging,
                source=clone_source,
                branch=branch,
                token=acquired.credential.use_now(bytes) if acquired else b"",
                runtime_uid=runtime_uid,
                runtime_gid=runtime_gid,
                endpoint=identity.endpoint,
                commit_sha=source.repository_commit_sha,
            )
            clone_candidate = None
            reference_failed = False
            if reference_cache is not None and scope is not None:
                with reference_cache.borrow(scope) as available:
                    if available:
                        try:
                            clone_candidate = await self._clone_into_volume(
                                **clone_arguments, reference_scope=scope,
                            )
                        except (HarnessPlatformError, TimeoutError):
                            # Discard the attempt, not authorization. A clean
                            # retry still uses the exact acquired source token.
                            reference_failed = True
                if reference_failed:
                    reference_cache.discard(scope)
                    _LOGGER.info("Workspace reference fallback: private clone required")
            if clone_candidate is None:
                clone_candidate = await self._clone_into_volume(**clone_arguments)
                if reference_cache is not None and scope is not None:
                    with reference_cache.seed_reservation(scope, clone_candidate) as reserved:
                        if reserved:
                            try:
                                await self._seed_reference(
                                    cache=reference_cache, scope=scope,
                                    checkout=clone_candidate, staging=staging,
                                )
                            except Exception:
                                _LOGGER.info("Workspace reference seed unavailable")
            if source.repository_commit_sha:
                # The initial branch receipt is part of the unpublished
                # checkout. A crash after promotion must not leave a detached
                # candidate that cannot prove whether branch initialization ran.
                target_branch = str(spec.get("targetBranch") or "").strip()
                if source.kind == "repository" and target_branch:
                    await self._prepare_target_branch(
                        clone_candidate, target_branch=target_branch,
                        runtime_uid=runtime_uid, runtime_gid=runtime_gid,
                        allow_initialization=True,
                        initial_commit_sha=source.repository_commit_sha,
                    )
                await self._verify_initial_repository_pin(
                    clone_candidate, source.repository_commit_sha,
                    runtime_uid=runtime_uid, runtime_gid=runtime_gid,
                )
            # Only a new shared lease can lend physical extent comparison.
            # The checkout is independently recoverable before this optional
            # optimization, and the kernel never substitutes differing bytes.
            if reference_cache is not None and scope is not None:
                from moonmind.omnigent.host_services.git_pack_reuse import reuse_git_packs

                with reference_cache.borrow(scope) as available:
                    if available:
                        try:
                            task = asyncio.create_task(asyncio.to_thread(
                                reuse_git_packs, reference_cache.root / scope,
                                clone_candidate,
                            ))
                            try:
                                reuse = await asyncio.shield(task)
                            except asyncio.CancelledError:
                                while not task.done():
                                    try:
                                        await asyncio.shield(task)
                                    except asyncio.CancelledError:
                                        continue
                                task.result()
                                raise
                            _LOGGER.info(
                                "Workspace pack reuse: hits=%s reused_bytes=%s fallback=%s",
                                reuse.hits, reuse.reused_bytes, reuse.fallback,
                            )
                        except Exception:
                            _LOGGER.info("Workspace physical reuse unavailable")
            _promote_absent_checkout(clone_candidate, candidate)

        finally:
            if acquired is not None:
                acquired.credential.clear()
            if staging is not None:
                await asyncio.to_thread(shutil.rmtree, staging, ignore_errors=True)

    async def _remove_reference_container(self, name: str) -> None:
        async def remove() -> None:
            try:
                async with asyncio.timeout(15):
                    await self._runner(["docker", "rm", "-f", name])
            except Exception:
                _LOGGER.info("Reference reader container removal unavailable; daemon lease retained")

        task = asyncio.create_task(remove())
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
        task.result()

    async def _seed_reference(
        self, *, cache: GitReferenceCache, scope: str, checkout: Path, staging: Path,
    ) -> None:
        """Build a separate bare reference from the trusted fresh checkout."""
        seed = staging / "reference-seed"
        image = os.getenv("MOONMIND_WORKSPACE_GIT_IMAGE", "alpine/git:v2.43.0")
        source_path = "/work/" + checkout.relative_to(self._root).as_posix()
        seed_path = "/work/" + seed.relative_to(self._root).as_posix()
        # No network, no credential, no hardlinks, no inherited Git config.
        # safe.directory is the exact private checkout chowned to the runtime.
        script = (
            'set -eu; umask 077; '
            'env -i PATH="$PATH" HOME=/nonexistent GIT_CONFIG_NOSYSTEM=1 '
            'GIT_CONFIG_GLOBAL=/dev/null GIT_TERMINAL_PROMPT=0 git '
            '-c safe.directory="$1" clone --bare --no-local --no-hardlinks -- "$1" "$2"; '
            'env -i PATH="$PATH" HOME=/nonexistent GIT_CONFIG_NOSYSTEM=1 '
            'GIT_CONFIG_GLOBAL=/dev/null git -C "$2" remote remove origin; '
            'env -i PATH="$PATH" HOME=/nonexistent GIT_CONFIG_NOSYSTEM=1 '
            'GIT_CONFIG_GLOBAL=/dev/null git -C "$2" fsck --full --no-reflogs'
        )
        argv = [
            "docker", "run", "--rm", "--network", "none", "-v",
            f"{self._workspace_volume}:/work", "--entrypoint", "/bin/sh",
            image, "-ceu", script, "--", source_path, seed_path,
        ]
        started = time.monotonic()
        code, _, _ = await self._runner(argv)
        if code == 0:
            size = cache.publish_seed(scope=scope, staging=seed)
            _LOGGER.info("Workspace reference seed: bytes=%s duration_s=%.3f",
                         size, time.monotonic()-started)

    async def _clone_into_volume(
        self,
        *,
        staging: Path,
        source: str,
        branch: str,
        token: bytes,
        runtime_uid: int,
        runtime_gid: int,
        endpoint: str = "https://github.com",
        commit_sha: str | None = None,
        reference_scope: str | None = None,
    ) -> Path:
        """Clone into the agent-workspaces volume through the Docker daemon.

        The worker image deliberately ships without a host ``git``; the same
        trusted Docker command boundary that mounts workspaces for hosts also
        performs the authenticated clone inside a disposable container.
        """

        image = os.getenv("MOONMIND_WORKSPACE_GIT_IMAGE", "alpine/git:v2.43.0")
        git_user_name, git_user_email = resolve_git_identity()
        clone_options = dict(
            volume=self._workspace_volume,
            source=source,
            branch=branch,
            image=image,
            git_user_name=git_user_name,
            git_user_email=git_user_email,
            authenticated=bool(token),
            endpoint=endpoint,
            commit_sha=commit_sha,
            reference_scope=reference_scope,
            report_transfer=os.getenv("MOONMIND_GIT_PACK_REUSE") == "1",
        )
        # The one-shot container reads the token on stdin and exposes it to Git
        # through an ephemeral credential helper. The clean source URL is the
        # only remote persisted in the authoritative workspace; credentials do
        # not enter Docker argv, container environment, or ``.git/config``.
        # The commit identity does persist there: it is deployment
        # configuration rather than a secret, and a skill that owns its own
        # publication has nowhere else to read one from.
        resume_pin = False
        started = time.monotonic()
        observed_pack_bytes = None
        attempts = 1 if reference_scope is not None else _CLONE_MAX_ATTEMPTS
        for attempt in range(1, attempts + 1):
            reference_container = (
                f"moonmind-git-reference-{uuid.uuid4().hex}"
                if reference_scope is not None else None
            )
            if not resume_pin:
                # A timeout kills the Docker client, but the daemon may still
                # write to that attempt. Never reuse its directory, even if
                # .git/HEAD exists: Git creates it before receiving objects.
                prefix = "reference-repository" if reference_scope is not None else "repository"
                target = staging / f"{prefix}-{attempt}"
            argv = build_daemon_git_clone_argv(
                **clone_options,
                target_in_volume=target.relative_to(self._root).as_posix(),
                resume_pinned_checkout=resume_pin,
            )
            if reference_container is not None:
                # An uncertain Docker CLI must not leave an unbounded reader.
                # The daemon-side flock below remains the actual deletion fence
                # even when the worker is canceled, lost, or cleanup is blocked.
                argv[3:3] = ["--name", reference_container]
            try:
                code, stdout, stderr = await self._runner(argv, token)
            except asyncio.CancelledError:
                if reference_container is not None:
                    await self._remove_reference_container(reference_container)
                raise
            except TimeoutError:
                if reference_container is not None:
                    await self._remove_reference_container(reference_container)
                detail = "clone command timed out"
                transient = True
                resume_pin = False
            else:
                if code == 0:
                    observed_pack_bytes = _observed_pack_bytes(stderr or "")
                    break
                if reference_container is not None:
                    await self._remove_reference_container(reference_container)
                detail = (stderr or "").strip()[-300:]
                transient = _is_transient_clone_failure(stderr or "")
                # Only a completed command with the trusted post-clone marker
                # can resume a pinned fetch without repeating the clone.
                resume_pin = (
                    commit_sha is not None
                    and _PINNED_CLONE_READY in (stdout or "").splitlines()
                    and (target / ".git" / "HEAD").is_file()
                )
            if not transient or attempt == attempts:
                raise HarnessPlatformError(
                    "sandbox workspace clone failed for the requested branch"
                    + (f": {detail}" if detail else ""),
                    code=HarnessPlatformFailure.OMNIGENT_HOST_LAUNCH_FAILED,
                )
            delay = 2**attempt
            _LOGGER.warning(
                "Sandbox workspace clone transport failure; "
                "retrying attempt %s/%s in %ss",
                attempt + 1,
                _CLONE_MAX_ATTEMPTS,
                delay,
            )
            await asyncio.sleep(delay)
        ownership_argv = build_daemon_workspace_chown_argv(
            volume=self._workspace_volume,
            target_in_volume=target.relative_to(self._root).as_posix(),
            runtime_uid=runtime_uid,
            runtime_gid=runtime_gid,
            image=image,
        )
        code, _stdout, stderr = await self._runner(ownership_argv)
        if code != 0:
            detail = (stderr or "").strip()[-300:]
            raise HarnessPlatformError(
                "sandbox workspace ownership handoff failed"
                + (f": {detail}" if detail else ""),
                code=HarnessPlatformFailure.OMNIGENT_HOST_LAUNCH_FAILED,
            )
        if reference_scope is not None or os.getenv("MOONMIND_GIT_PACK_REUSE") == "1":
            _LOGGER.info(
                "Workspace clone: reference_hit=%s duration_s=%.3f observed_pack_bytes=%s",
                reference_scope is not None, time.monotonic() - started,
                observed_pack_bytes,
            )
        return target


def _promote_absent_checkout(staging: Path, candidate: Path) -> None:
    """Atomically publish verified bytes without replacing even an empty target."""
    # The Linux workspace owner already fences sibling materializers. NOREPLACE
    # additionally protects a destination created outside that owner fence.
    libc = ctypes.CDLL(None, use_errno=True)
    rename = getattr(libc, "renameat2", None)
    if rename is None:
        raise HarnessPlatformError(
            "atomic checkout promotion is unavailable",
            code=HarnessPlatformFailure.OMNIGENT_HOST_LAUNCH_FAILED,
        )
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    if rename(-100, os.fsencode(staging), -100, os.fsencode(candidate), 1) != 0:
        error = ctypes.get_errno()
        raise HarnessPlatformError(
            "checkout destination already exists" if error == errno.EEXIST
            else "atomic checkout promotion failed",
            code=HarnessPlatformFailure.OMNIGENT_HOST_LAUNCH_FAILED,
        )


def build_daemon_git_clone_argv(
    *,
    volume: str,
    target_in_volume: str,
    source: str,
    branch: str,
    image: str,
    git_user_name: str,
    git_user_email: str,
    authenticated: bool = True,
    endpoint: str = "https://github.com",
    commit_sha: str | None = None,
    resume_pinned_checkout: bool = False,
    reference_scope: str | None = None,
    report_transfer: bool = False,
) -> list[str]:
    """Build a stdin-authenticated Docker argv for an in-volume git clone.

    The clone also writes the repository-local commit identity. The shared
    host image carries a credential helper and no ``[user]`` section, so a
    skill that owns its own publication has no identity to read unless the
    materialized repository already carries one.
    """

    if not _SAFE_VOLUME.fullmatch(volume):
        raise HarnessPlatformError(
            "agent workspace volume name is unavailable or unsafe",
            code=HarnessPlatformFailure.OMNIGENT_HOST_LAUNCH_FAILED,
        )
    from moonmind.omnigent.repository_sources import anonymous_https_repository_source

    anonymous_remote = anonymous_https_repository_source(source) if not authenticated else None
    if not (
        anonymous_remote and anonymous_remote[1] == endpoint
        or normalize_github_clone_source(source, endpoint=endpoint) == source
    ):
        raise HarnessPlatformError(
            "sandbox workspace clone source is unavailable or unsafe",
            code=HarnessPlatformFailure.OMNIGENT_HOST_LAUNCH_FAILED,
        )
    if commit_sha is not None and re.fullmatch(r"[0-9a-f]{40}", commit_sha) is None:
        raise HarnessPlatformError(
            "sandbox repository commit must be a full SHA",
            code=HarnessPlatformFailure.OMNIGENT_HOST_LAUNCH_FAILED,
        )
    if resume_pinned_checkout and commit_sha is None:
        raise HarnessPlatformError(
            "resuming checkout requires an admitted repository pin",
            code=HarnessPlatformFailure.OMNIGENT_HOST_LAUNCH_FAILED,
        )
    reference_option = ""
    if reference_scope is not None:
        if not authenticated or not valid_scope(reference_scope) or resume_pinned_checkout:
            raise HarnessPlatformError(
                "workspace reference cache authority is unavailable or unsafe",
                code=HarnessPlatformFailure.OMNIGENT_HOST_LAUNCH_FAILED,
            )
        reference_option = (
            "--reference " + shlex.quote(f"/work/{REFERENCE_DIRECTORY}/{reference_scope}")
            + " --dissociate "
        )
    host = github_host_from_endpoint(endpoint) if authenticated else ""
    identity_name = str(git_user_name or "").strip()
    identity_email = str(git_user_email or "").strip()
    if not identity_name or not identity_email:
        raise HarnessPlatformError(
            "sandbox workspace commit identity is incomplete",
            code=HarnessPlatformFailure.OMNIGENT_HOST_LAUNCH_FAILED,
        )
    # A clean process environment and disabled inherited Git configuration
    # prevent ambient credentials, headers, helpers, and .netrc from winning.
    git_environment = (
        'env -i PATH="$PATH" HOME=/nonexistent GIT_CONFIG_NOSYSTEM=1 '
        "GIT_CONFIG_GLOBAL=/dev/null GIT_TERMINAL_PROMPT=0 "
    )
    # An empty branch omits ``--branch`` so Git checks out the remote HEAD.
    script = (
        "set -eu; umask 077; "
        'if [ -n "$1" ]; then git check-ref-format --branch "$1" >/dev/null; fi; '
    )
    helper_option = ""
    credential_environment = ""
    if authenticated:
        script += (
            "token_file=$(mktemp); "
            "trap 'rm -f \"$token_file\"' EXIT HUP INT TERM; "
            'cat > "$token_file"; '
            'credential_helper=\'!f() { test "$1" = get || exit 0; '
            "protocol=; host=; path=; while IFS= read -r field; do "
            'case "$field" in protocol=*) protocol=${field#*=};; '
            "host=*) host=${field#*=};; path=*) path=${field#*=};; esac; done; "
            'test "$protocol" = https && test "$host" = "$MM_GIT_HOST" && '
            'test "$path" = "$MM_GIT_REPOSITORY_PATH" || exit 0; '
            'printf "username=x-access-token\\npassword="; '
            'cat "$MM_GIT_TOKEN_FILE"; printf "\\n"; }; f\'; '
        )
        credential_environment = (
            'MM_GIT_TOKEN_FILE="$token_file" '
            f"MM_GIT_HOST={shlex.quote(host)} "
            'MM_GIT_REPOSITORY_PATH="${2#https://*/}" '
        )
        helper_option = '-c "credential.helper=$credential_helper" '
    clone_script = (
        git_environment + credential_environment + "git "
        "-c credential.helper= -c credential.useHttpPath=true -c http.extraHeader= "
        "-c http.followRedirects=false "
        + helper_option
        + "clone "
        + reference_option
        + ("--progress " if report_transfer else "")
        + '${1:+--branch "$1"} --single-branch -- "$2" "$3"; '
    )
    if not resume_pinned_checkout:
        script += clone_script
    script += (
        'git -C "$3" config --local user.name "$4"; '
        'git -C "$3" config --local user.email "$5"'
    )
    if commit_sha is not None:
        script += (
            f"; printf '%s\\n' '{_PINNED_CLONE_READY}'; "
            + git_environment + credential_environment + "git "
            "-c credential.helper= -c credential.useHttpPath=true -c http.extraHeader= "
            "-c http.followRedirects=false " + helper_option
            + '-C "$3" fetch --no-tags '
            + ("--progress " if report_transfer else "")
            + '-- "$2" "$6"; '
            + git_environment + 'git -C "$3" checkout --detach "$6"; '
            + 'test "$(' + git_environment + 'git -C "$3" rev-parse HEAD)" = "$6"'
        )
    if reference_scope is not None:
        # The reference never becomes part of the promoted workspace. Check
        # all object contents and actual ref connectivity, not only its HEAD.
        script += (
            '; test ! -e "$3/.git/objects/info/alternates"; '
            'test ! -e "$3/.git/objects/info/http-alternates"; '
            'test ! -e "$3/.git/commondir"; test ! -e "$3/.git/shallow"; '
            'for item in objects/info/alternates objects/info/http-alternates '
            'commondir shallow; do test ! -L "$3/.git/$item"; done; '
            + git_environment + 'git -C "$3" fsck --full --no-reflogs'
        )
    if reference_scope is not None:
        cache_lock = shlex.quote(f"/work/{REFERENCE_DIRECTORY}/.lock")
        # Same shared kernel lock as the worker/GC. The outer shell keeps FD 9
        # open throughout the daemon-side timeout; its children inherit the
        # descriptor too. Client timeout, worker death and delayed container
        # startup cannot turn a temporary borrow into an unfenced cache read.
        # Missing flock/timeout is a safe private-clone fallback, never an
        # unleased reference. The lock is opened read-only, without creation.
        script = (
            f"set -eu; test -f {cache_lock}; test ! -L {cache_lock}; "
            f"exec 9<{cache_lock}; "
            'if command -v flock >/dev/null 2>&1; then flock -n -s 9; '
            'else busybox flock -n -s 9; fi; '
            'timeout -k 10 600 /bin/sh -ceu ' + shlex.quote(script) + ' -- "$@"'
        )
    return [
        "docker",
        "run",
        "--rm",
        "-i",
        "-v",
        f"{volume}:/work",
        "--entrypoint",
        "/bin/sh",
        image,
        "-ceu",
        script,
        "--",
        branch,
        source,
        "/work/" + target_in_volume.lstrip("/"),
        identity_name,
        identity_email,
        *([commit_sha] if commit_sha is not None else []),
    ]


def build_daemon_workspace_branch_argv(
    *, volume: str, target_in_volume: str, target_branch: str,
    runtime_uid: int, runtime_gid: int, image: str, allow_initialization: bool,
    initial_commit_sha: str | None = None,
) -> list[str]:
    """Prepare a fresh local branch, then preserve candidate changes on redelivery."""
    from moonmind.omnigent.host_services.launcher import docker_attachment_mount

    target = Path(target_in_volume)
    if (
        not _SAFE_VOLUME.fullmatch(volume)
        or len(target_branch) > 400
        or target.is_absolute()
        or not target.parts
    ):
        raise HarnessPlatformError(
            "workspace branch preparation authority is unavailable or unsafe",
            code=HarnessPlatformFailure.OMNIGENT_HOST_LAUNCH_FAILED,
        )
    if initial_commit_sha is not None and (
        not allow_initialization or re.fullmatch(r"[0-9a-f]{40}", initial_commit_sha) is None
    ):
        raise HarnessPlatformError(
            "initial branch commit requires a fresh full-SHA checkout",
            code=HarnessPlatformFailure.OMNIGENT_HOST_LAUNCH_FAILED,
        )
    mount = docker_attachment_mount({
        "kind": "volume", "sourceRef": volume, "targetPath": "/work",
        "subPath": target.as_posix(), "accessMode": "read-write",
    })
    initial_selection = (
        'git -C "$1" switch --no-guess -C "$2" "$4"; '
        if initial_commit_sha is not None else ""
    )
    script = (
        "set -eu; umask 077; "
        'git() { env -i PATH="$PATH" GIT_CONFIG_NOSYSTEM=1 '
        'GIT_CONFIG_GLOBAL=/dev/null GIT_TERMINAL_PROMPT=0 git "$@"; }; '
        'git check-ref-format --branch "$2" >/dev/null; '
        'recorded=$(git -C "$1" config --local --get moonmind.initialTargetBranch || true); '
        'if [ -n "$recorded" ]; then '
        'test "$recorded" = "$2" || { echo "workspace branch intent conflicts" >&2; exit 75; }; '
        'exit 0; fi; '
        + initial_selection
        + 'current=$(git -C "$1" symbolic-ref --quiet --short HEAD || true); '
        'if [ "$current" != "$2" ]; then '
        'test "$3" = initialize || { '
        'echo "existing workspace branch preparation is uncertain; candidate preserved" >&2; exit 75; }; '
        'if git -C "$1" show-ref --verify --quiet "refs/heads/$2"; then '
        'git -C "$1" switch --no-guess "$2"; '
        'else git -C "$1" switch --no-guess -c "$2"; fi; fi; '
        'git -C "$1" config --local moonmind.initialTargetBranch "$2"'
    )
    return [
        "docker", "run", "--rm", "--network", "none", "--read-only",
        "--user", f"{runtime_uid}:{runtime_gid}", "--mount", mount,
        "--entrypoint", "/bin/sh", image, "-ceu", script, "--",
        "/work", target_branch,
        "initialize" if allow_initialization else "retain",
        *([initial_commit_sha] if initial_commit_sha is not None else []),
    ]


def build_daemon_workspace_chown_argv(
    *,
    volume: str,
    target_in_volume: str,
    runtime_uid: int,
    runtime_gid: int,
    image: str,
) -> list[str]:
    """Build the bounded ownership handoff for a daemon-created checkout."""

    if not _SAFE_VOLUME.fullmatch(volume):
        raise HarnessPlatformError(
            "agent workspace volume name is unavailable or unsafe",
            code=HarnessPlatformFailure.OMNIGENT_HOST_LAUNCH_FAILED,
        )
    target = Path(target_in_volume)
    if (
        target.is_absolute()
        or not target.parts
        or ".." in target.parts
        or runtime_uid <= 0
        or runtime_gid <= 0
    ):
        raise HarnessPlatformError(
            "sandbox workspace ownership target is unavailable or unsafe",
            code=HarnessPlatformFailure.OMNIGENT_HOST_LAUNCH_FAILED,
        )
    return [
        "docker",
        "run",
        "--rm",
        "-v",
        f"{volume}:/work",
        "--entrypoint",
        "/bin/chown",
        image,
        "-R",
        "--",
        f"{runtime_uid}:{runtime_gid}",
        "/work/" + target.as_posix(),
    ]


def _rmdir_if_empty(path: Path) -> None:
    try:
        if path.is_dir() and not any(path.iterdir()):
            path.rmdir()
    except OSError:
        # Best-effort cleanup of an empty workspace directory. A concurrent
        # writer, a race with another cleanup, or a read-only mount must not
        # fail the caller: the directory is left in place for the next sweep.
        pass


__all__ = [
    "OmnigentWorkspaceMaterializer",
    "build_daemon_git_clone_argv",
    "build_daemon_workspace_branch_argv",
    "build_daemon_workspace_chown_argv",
    "normalize_github_clone_source",
    "resolve_daemon_attachment_source",
    "resolve_daemon_workspace_root",
]
