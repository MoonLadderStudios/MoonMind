"""Production lifecycle for ``generic-omnigent-host@1``.

Harness-specific compatibility is selected by persisted catalog, Host Class,
and materializer data. This coordinator owns only the common fenced lifecycle;
the existing Omnigent session driver owns provider interaction after creation.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Mapping

from moonmind.omnigent.control_plane import metrics as control_plane_metrics
from moonmind.omnigent.control_plane.cleanup_authority import (
    CanonicalCleanupClaim,
    CanonicalCleanupCompleted,
    cleanup_claim_token,
)
from moonmind.omnigent.attempt_completion import complete_skill_turns
from moonmind.omnigent.capture_settings import bind_retention_ceiling
from moonmind.omnigent.credential_materializers import (
    CredentialRuntimeHandle,
    credential_runtime_identity,
)
from moonmind.omnigent.harness_platform.execution_plan import (
    OmnigentExecutionPlanEnvelope,
    bind_omnigent_model_selection,
    execution_support_identity,
)
from moonmind.omnigent.harness_platform.failures import (
    HarnessPlatformError,
    HarnessPlatformFailure,
    artifact_storage_outage,
)
from moonmind.omnigent.realizers.turn_delivery import (
    admission_epoch,
    deliver_canonical_turn,
    execution_identity as _execution_identity,
    resolve_admission_session_id,
)
from moonmind.omnigent.runtime_bindings import (
    RuntimeBindingSessionAuthoritySink,
    RuntimeBindingState,
    StableRuntimeBinding,
    cleanup_failure_code,
    record_cleanup_failure,
    stable_binding_id,
)
from moonmind.omnigent.task_cancellation import cancel_and_wait
from moonmind.schemas.agent_runtime_models import (
    AgentAdmissionRecovery,
    AgentExecutionRequest,
    AgentRunResult,
)
from moonmind.schemas.temporal_activity_models import AcceptedRepositoryEvidence


logger = logging.getLogger(__name__)

#: The generic host realizer is one cleanup owner of a canonical session.
_GENERIC_HOST_CLEANUP_OWNER = "omnigent_generic_host"

#: Distinguishes "this owner lost the shared cleanup claim" from "no control
#: plane is wired", which must stay runnable in unit harnesses.
_CLEANUP_NOT_OWNED = object()

#: Waits between publication attempts. Other failures retry twice, quickly. A
#: failure the publisher classifies as a git hosting outage keeps retrying with
#: growing back-off until its waits would pass the window: GitHub Git incidents
#: have lasted 70 to 105 minutes, so a few minutes reported saved work
#: unpublished mid-outage. The step's execution allowance still bounds each wait.
_PUBLICATION_RETRY_DELAYS_SECONDS = (1, 2)
_TRANSIENT_PUBLICATION_RETRY_DELAYS_SECONDS = (60, 240, 600)
_TRANSIENT_PUBLICATION_WINDOW_SECONDS = 2 * 60 * 60

#: Waits between saves of a finished turn's workspace while artifact storage is
#: full or unreachable. The disk behind it fills between hourly cleanups, so
#: saves outlast one cleanup cycle, the window artifact-writing Activities use.
#: The provider turn is already durable; a successor would bill it again.
_STORAGE_SAVE_RETRY_DELAYS_SECONDS = (15.0, 30.0, 60.0, 120.0, 300.0)
_STORAGE_SAVE_WINDOW_SECONDS = 75 * 60


def _windowed_retry_delay(
    attempt: int, delays: tuple[float, ...], window_seconds: float
) -> float | None:
    waits = [delays[min(index, len(delays) - 1)] for index in range(attempt + 1)]
    return waits[-1] if sum(waits) <= window_seconds else None


def _publication_retry_delay(attempt: int, *, transient: bool) -> float | None:
    """Return the wait after failed ``attempt``, or ``None`` once exhausted.

    The schedule depends only on the attempt index, so a replacement worker
    continues the recorded schedule instead of opening another window.
    """

    if not transient:
        delays = _PUBLICATION_RETRY_DELAYS_SECONDS
        return delays[attempt] if attempt < len(delays) else None
    return _windowed_retry_delay(
        attempt,
        _TRANSIENT_PUBLICATION_RETRY_DELAYS_SECONDS,
        _TRANSIENT_PUBLICATION_WINDOW_SECONDS,
    )


def _publication_exhausted(
    result: AgentRunResult, failure: dict[str, Any], *, saved: Any
) -> AgentRunResult:
    summary = "Agent work is saved; repository publication exhausted its retry budget"
    return result.model_copy(
        update={
            "failure_class": "integration_error",
            "provider_error_code": failure["code"],
            "failure_id": failure["code"],
            "retry_recommendation": "do_not_retry",
            "retry_disposition": "no_retry",
            "objective_outcome": "failed",
            "summary": (
                f"{summary}: {failure['message']}"
                if failure.get("message")
                else f"{summary}."
            ),
            "metadata": {
                **(result.metadata or {}),
                "unfinishedPhase": "publication",
                "workPreserved": bool(saved),
            },
        }
    )


def _storage_save_exhausted(
    result: AgentRunResult, failure: BaseException
) -> AgentRunResult:
    """End a finished turn whose save outlasted artifact storage's window.

    Cleanup keeps the unsaved workspace. Restarting the step would bill the
    finished turn again from nothing saved, so the step stops instead.
    """

    return result.model_copy(
        update={
            "failure_class": "integration_error",
            "provider_error_code": (
                HarnessPlatformFailure.OMNIGENT_ARTIFACT_STORAGE_UNAVAILABLE.value
            ),
            "retry_recommendation": "do_not_retry",
            "retry_disposition": "no_retry",
            "objective_outcome": "failed",
            "summary": (
                f"{failure}. The agent's turn finished, but its workspace could "
                "not be saved before the storage outage window closed; cleanup "
                "keeps the unsaved workspace."
            ),
            "metadata": {
                **(result.metadata or {}),
                "artifactStorageFailureCode": getattr(failure, "code", None),
                "unfinishedPhase": "save",
                "workPreserved": False,
            },
        }
    )


#: Waits before re-running an unacknowledged host stop that would otherwise
#: license a successor Step Execution beside a possibly running predecessor.
_PREDECESSOR_STOP_RETRY_DELAYS_SECONDS = (5, 15, 45)

#: Bounds one run-boundary account-usage read: its probe kills itself within
#: about a minute, and a slow read must not hold up a launch or a release.
_ACCOUNT_USAGE_CAPTURE_SECONDS = 90.0


@dataclass(frozen=True)
class _CapabilityRenewalSchedule:
    """When a live host's lease-scoped capabilities are next re-minted."""

    renew: Callable[[], Awaitable[tuple[str, ...]]]
    interval_seconds: float
    due_at: float


#: How long before an expiring gh issuance lapses its projection is re-issued.
_GITHUB_PROJECTION_REFRESH_LEAD_SECONDS = 600.0


@dataclass(frozen=True)
class _GithubProjectionRenewal:
    """When a live host's agent-side gh projection is next re-issued."""

    refresh: Callable[[], Awaitable[str | None]]
    due_at: float


def _github_refresh_due(
    expires_at: str | None, *, minimum_seconds: float
) -> float | None:
    """Monotonic time to re-issue an issuance expiring at ``expires_at``.

    ``None`` means the issuance does not expire (a PAT) and needs no refresh.
    An issuance shorter than the lead is still refreshed no more often than
    ``minimum_seconds``.
    """

    if not expires_at:
        return None
    expiry = datetime.fromisoformat(str(expires_at).replace("Z", "+00:00"))
    if expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=timezone.utc)
    remaining = (expiry - datetime.now(timezone.utc)).total_seconds()
    return time.monotonic() + max(
        minimum_seconds, remaining - _GITHUB_PROJECTION_REFRESH_LEAD_SECONDS
    )


def _cleanup_outcome_label(*, cancelled: bool, released: bool) -> str:
    """Return the bounded cleanup outcome for one terminal execution.

    ``released`` means this owner durably reached the cleaned state and released
    every resource it held. An unreleased outcome stays durably
    ``cleanup_pending`` for the janitor, which is a leak until that janitor
    completes it -- never a clean terminal state.
    """

    if cancelled:
        return "cancelled_clean" if released else "cancelled_incomplete"
    return "completed_clean" if released else "leaked"


def _carry_host_logs(host_evidence: Any, prior_host_evidence: Any) -> Any:
    """Fold a host log tail captured by an earlier removal into this evidence.

    When the runtime removed the host on a registration or attestation failure,
    the realizer's own cleanup finds no container and captures nothing; the
    earlier capture is the only log evidence and must not be discarded.
    """

    if not isinstance(host_evidence, dict) or not isinstance(prior_host_evidence, dict):
        return host_evidence
    if "hostLogs" in host_evidence or not any(
        key.startswith("hostLogs") for key in prior_host_evidence
    ):
        return host_evidence
    return {
        **host_evidence,
        **{
            key: value
            for key, value in prior_host_evidence.items()
            if key.startswith("hostLogs")
        },
    }


def _records_completed_compute(binding: StableRuntimeBinding) -> bool:
    """Whether a binding durably holds its finished provider work."""

    phases = binding.phaseResults or {}
    return (
        binding.terminalResult is not None
        or "publication" in phases
        or ("workspace" in phases and "compute" in phases)
    )


class GenericOmnigentHostRealizer:
    ref = "generic-omnigent-host@1"
    authority_kinds = ("model", "repository")
    #: Reads a held profile's account usage as its owner (see
    #: :func:`capture_owned_usage`); ``None`` skips run-boundary reads.
    _account_usage_capture: Callable[..., Awaitable[Any]] | None = None

    def __init__(
        self,
        *,
        runtime_binding_store: Any,
        provider_lease_coordinator: Any,
        credential_provisioning_service: Any,
        host_lease_repository: Any,
        host_runtime: Any,
        planned_host_resolver: Callable[..., Awaitable[tuple[Any, Any]]],
        session_driver: Callable[..., Awaitable[AgentRunResult]],
        session_cleanup_service: Any,
        workspace_publisher: Any,
        request_input_binder: Callable[
            [AgentExecutionRequest], Awaitable[AgentExecutionRequest]
        ],
        artifact_gateway: Any | None = None,
        turn_command_service: Any | None = None,
        cleanup_authority: Any | None = None,
        host_capacity_admission: Any | None = None,
        execution_state_notifier: (
            Callable[[str, str, str], Awaitable[None]] | None
        ) = None,
        deployment_validator: Callable[[Any], Awaitable[None]] | None = None,
        execution_owner: Callable[[], dict[str, str] | None] | None = None,
        account_usage_capture: Callable[..., Awaitable[Any]] | None = None,
        host_container_job_cleanup: (
            Callable[[str], Awaitable[Mapping[str, Any]]] | None
        ) = None,
        heartbeat_interval_seconds: float = 60.0,
        heartbeat_ttl_seconds: int = 900,
    ) -> None:
        dependencies = (
            runtime_binding_store,
            provider_lease_coordinator,
            credential_provisioning_service,
            host_lease_repository,
            host_runtime,
            planned_host_resolver,
            session_driver,
            session_cleanup_service,
            workspace_publisher,
            request_input_binder,
        )
        if any(item is None for item in dependencies):
            raise HarnessPlatformError(
                "generic Omnigent realizer dependencies are incomplete",
                code=HarnessPlatformFailure.OMNIGENT_GENERIC_REALIZER_NOT_READY,
            )
        self._runtime_bindings = runtime_binding_store
        self._provider_leases = provider_lease_coordinator
        self._credentials = credential_provisioning_service
        self._host_leases = host_lease_repository
        self._host_runtime = host_runtime
        self._resolve_host = planned_host_resolver
        self._session_driver = session_driver
        self._session_cleanup = session_cleanup_service
        self._workspace_publisher = workspace_publisher
        self._bind_request_inputs = request_input_binder
        self._artifacts = artifact_gateway
        self._execution_owner = execution_owner
        self._account_usage_capture = account_usage_capture
        # Stops container jobs the agent launched from this host (for example
        # its Python tests), so cancelling the step cleans up the job too
        # instead of leaving it to its own timeout. ``None`` keeps harnesses
        # without a container-job store runnable.
        self._host_container_job_cleanup = host_container_job_cleanup
        self._turn_commands = turn_command_service
        # The generic host is one cleanup owner of a canonical session. It shares
        # the control-plane cleanup aggregate with the legacy session supervisor
        # so an admitted turn's cleanup fence applies to a real janitor
        # (#3707 §4). ``None`` keeps unit harnesses that do not wire the control
        # plane runnable, exactly like ``turn_command_service``.
        self._cleanup_authority = cleanup_authority
        # Aggregate machine capacity and the bounded cold-launch rate are
        # governed independently of Provider Profile capacity
        # (MoonLadderStudios/MoonMind#3878 invariant 7). The AgentRun workflow
        # reserves this provisionally before the Activity starts; enforcing it
        # again here keeps a direct realizer call from oversubscribing the
        # machine, and never waits inside the Activity.
        self._host_capacity_admission = host_capacity_admission
        # The AgentRun workflow admits Provider Profile capacity before this
        # Activity starts and passes the admitted lease in, so this lifecycle
        # confirms rather than queues for capacity. The notifier projects the
        # authoritative launch state into the owning user workflow without
        # moving or duplicating lease semantics.
        self._execution_state_notifier = execution_state_notifier
        if deployment_validator is None:
            from moonmind.omnigent.deployment_identity import (
                assert_plan_matches_deployed_runtime,
            )

            deployment_validator = assert_plan_matches_deployed_runtime
        self._deployment_validator = deployment_validator
        if heartbeat_interval_seconds <= 0 or heartbeat_ttl_seconds <= 0:
            raise ValueError("generic host heartbeat interval and TTL must be positive")
        self._heartbeat_interval = heartbeat_interval_seconds
        self._heartbeat_ttl = heartbeat_ttl_seconds

    async def execute(
        self,
        request: AgentExecutionRequest,
        plan: OmnigentExecutionPlanEnvelope,
    ) -> AgentRunResult:
        """Fence one canonical delivery command around the generic lifecycle."""

        from moonmind.omnigent.harness_platform.credential_bindings import (
            assert_agent_execution_authority,
        )

        assert_agent_execution_authority(plan.payload.credentialBindings)

        await self._host_runtime.validate_repository_intent(
            request=request, plan=plan
        )

        if plan.payload.executionRealizerRef != self.ref:
            raise HarnessPlatformError(
                f"plan realizer {plan.payload.executionRealizerRef} != {self.ref}",
                code=HarnessPlatformFailure.OMNIGENT_EXECUTION_REALIZER_UNAVAILABLE,
            )
        # A contradictory model cannot enter the canonical command journal or
        # consume credential/host capacity. Native creation uses this same pair.
        request = bind_omnigent_model_selection(
            request,
            model=plan.payload.modelConfig.qualifiedId,
            effort=plan.payload.modelConfig.effort,
            harness_id=plan.payload.harnessId,
            model_options=plan.payload.modelConfig.normalizedOptions,
        )
        completed = await self._runtime_bindings.get(
            stable_binding_id(
                execution_plan_ref=plan.planRef,
                idempotency_key=request.idempotency_key,
                admission_epoch=admission_epoch(request),
            )
        )
        if completed is not None and completed.state is RuntimeBindingState.cleaned:
            return await self._reconcile_finalization(request, completed)

        # Readiness is a no-side-effect precondition, before canonical command
        # ownership. A failure inside delivery would park that command as
        # delivery-unknown and prohibit a safe retry after discovery recovers.
        # An owned host retains its recorded attestation/reattachment authority.
        if completed is None or not completed.hostLeaseRef:
            await self._deployment_validator(plan.payload)

        return await deliver_canonical_turn(
            self._turn_commands,
            request=request,
            plan=plan,
            command_type="execute_admitted_plan",
            operation=lambda: self._execute_lifecycle(request, plan),
            session_id=(
                await self._recovered_session_id(completed) if completed else None
            ),
        )

    async def _codex_file_seed_receipt(
        self, *, request, plan, binding, acquired, selected_home, configuration, capture,
    ):
        """Freeze nonsecret seed data before any host can consume it."""
        from moonmind.omnigent.codex_file_seeds import required_seed_paths, validate_seed_capture
        from moonmind.provider_profiles.codex_configuration import validate_oauth_configuration
        from moonmind.omnigent.runtime_bindings import codex_seed_predecessor

        if self._artifacts is None or request.step_execution is None:
            raise HarnessPlatformError("Codex file seeds require durable execution authority",
                code=HarnessPlatformFailure.OMNIGENT_RUNTIME_BINDING_CONFLICT)
        phase = "codexFileSeeds:" + acquired.slot
        identity = {
            "configurationDigest": "sha256:" + hashlib.sha256(json.dumps(
                configuration, sort_keys=True, separators=(",", ":"),
            ).encode()).hexdigest(),
            "providerProfileRef": acquired.provider_profile_ref,
            "credentialGeneration": acquired.credential_generation,
            "volumeRef": selected_home.volume_ref,
            "targetPath": selected_home.target_path,
        }
        step = request.step_execution
        source_identity = {"workflowId": step.workflow_id, "runId": step.run_id,
            "logicalStepId": step.logical_step_id, "executionOrdinal": step.execution_ordinal}
        paths = required_seed_paths(configuration)

        async def read(receipt):
            if not isinstance(receipt, dict) or any(receipt.get(key) != value for key, value in identity.items()):
                raise ValueError("Codex seed receipt conflicts with frozen provider configuration")
            source = receipt.get("sourceIdentity") or {}
            if any(source.get(key) != source_identity[key] for key in ("workflowId", "runId", "logicalStepId")) or type(source.get("executionOrdinal")) is not int or source["executionOrdinal"] > step.execution_ordinal:
                raise ValueError("Codex seed receipt belongs to a different execution")
            body = await self._artifacts.read_bytes(receipt["artifactRef"])
            if len(body) > 512 * 1024 or "sha256:" + hashlib.sha256(body).hexdigest() != receipt.get("contentDigest"):
                raise ValueError("Codex seed artifact digest or size is invalid")
            seeds = validate_seed_capture(json.loads(body), paths)
            validate_oauth_configuration({**configuration, "fileSeeds": seeds})
            return seeds

        binding = await self._runtime_bindings.get(binding.bindingId)
        await self._credentials.validate_file_seed_authority(request=request, binding=binding)
        recorded = (binding.phaseResults or {}).get(phase)
        if recorded is not None:
            return binding, await read(recorded)
        predecessor = await codex_seed_predecessor(
            request=request, plan=plan, binding=binding,
            store=self._runtime_bindings, artifacts=self._artifacts,
        )
        retained = (predecessor.phaseResults or {}).get(phase) if predecessor is not None else None
        if retained is not None:
            seeds = await read(retained)
            receipt = retained
        else:
            seeds = validate_seed_capture(await capture(), paths)
            # Refuse an unusable combined envelope before making a durable receipt.
            validate_oauth_configuration({**configuration, "fileSeeds": seeds})
            reference = await self._artifacts.write_json(
                request=request, name="codex-file-seeds.json", payload=seeds,
                link_type="evidence.codex_file_seeds",
            )
            body = await self._artifacts.read_bytes(reference)
            if validate_seed_capture(json.loads(body), paths) != seeds:
                raise ValueError("Codex file seed artifact differs from captured bytes")
            receipt = {**identity, "sourceIdentity": source_identity,
                "artifactRef": reference,
                "contentDigest": "sha256:" + hashlib.sha256(body).hexdigest()}
        await self._credentials.validate_file_seed_authority(request=request, binding=binding)
        sink = RuntimeBindingSessionAuthoritySink(self._runtime_bindings, binding)
        try:
            await sink.record_phase(phase, receipt)
        except Exception:
            # A lost response or racing retry can already have committed the first
            # receipt. Its verified value wins; never accept a second observation.
            current = await self._runtime_bindings.get(binding.bindingId)
            accepted = (current.phaseResults or {}).get(phase)
            if accepted is None:
                raise
            await self._credentials.validate_file_seed_authority(request=request, binding=current)
            return current, await read(accepted)
        await self._credentials.validate_file_seed_authority(request=request, binding=sink.binding)
        return sink.binding, seeds

    async def _execute_lifecycle(
        self,
        request: AgentExecutionRequest,
        plan: OmnigentExecutionPlanEnvelope,
    ) -> AgentRunResult:
        prior = await self._runtime_bindings.get(
            stable_binding_id(
                execution_plan_ref=plan.planRef,
                idempotency_key=request.idempotency_key,
                admission_epoch=admission_epoch(request),
            )
        )
        if prior is not None and prior.state is RuntimeBindingState.cleaned:
            return await self._reconcile_finalization(request, prior)

        workflow_id, step_execution_id = _execution_identity(request)
        acquired: tuple[Any, ...] = ()
        credential_handles: tuple[CredentialRuntimeHandle, ...] = ()
        binding: StableRuntimeBinding | None = None
        host_lease: Any | None = None
        host_context: dict[str, Any] | None = None
        prepared: Any | None = None
        result: AgentRunResult | None = None
        primary_error: BaseException | None = None
        cleanup_error: BaseException | None = None
        # Bounded migration telemetry (MoonLadderStudios/MoonMind#3833 required
        # work 11). The harness class is derived once, here, from the immutable
        # plan; no call site below names its own label.
        harness_id = plan.payload.harnessId
        launch_readiness_recorded = False
        # The attested-resume lifecycle is its own terminal telemetry owner.
        resume_owns_terminal_outcome = False

        try:
            admitted_capacity = request.admitted_provider_capacity
            if admitted_capacity is None:
                # Pre-#3878 dispatch: this Activity queues for capacity itself,
                # so project the wait into the owning user workflow.
                await self._notify_execution_state(
                    workflow_id,
                    "awaiting_slot",
                    "Waiting for Provider Profile capacity.",
                )
            provider_wait_started = time.monotonic()
            try:
                acquired = await self._provider_leases.acquire_all(
                    plan=plan,
                    workflow_id=workflow_id,
                    step_execution_id=step_execution_id,
                    idempotency_key=request.idempotency_key,
                    admitted_capacity=admitted_capacity,
                )
            except HarnessPlatformError as exc:
                if (
                    prior is not None
                    and exc.code
                    == HarnessPlatformFailure.OMNIGENT_PROVIDER_LEASE_UNAVAILABLE
                ):
                    # This admission lost its provider lease, so the AgentRun
                    # re-admits under a new epoch and never resumes this
                    # binding. Its owner is still running, so no janitor will
                    # reclaim the host an interrupted attempt launched for it:
                    # this execution drains it through the cleanup below.
                    # Cleanup must see every persisted resource, or it would
                    # mark the binding cleaned while its host lease still
                    # counts; on a partial load the binding stays recoverable.
                    try:
                        resources = await self._bound_cleanup_resources(prior)
                    except Exception:
                        logger.warning(
                            "Could not load cleanup resources for binding %s "
                            "after its provider lease was lost",
                            prior.bindingId,
                            exc_info=True,
                        )
                    else:
                        binding = prior
                        credential_handles, host_lease, host_context = resources
                raise
            finally:
                # The observed wait covers capacity queueing and any provider
                # cooldown the coordinator enforced, on the failing path too.
                control_plane_metrics.record_safely(
                    control_plane_metrics.record_provider_profile_wait,
                    harness_id=harness_id,
                    wait_seconds=time.monotonic() - provider_wait_started,
                )
            await self._notify_execution_state(
                workflow_id,
                "launching",
                "Preparing runtime: validating the execution host and selected model.",
            )
            materializers = {
                slot: value.materializerRef
                for slot, value in plan.payload.credentialBindings.items()
            }
            # Resume already-persisted pre-cutover admissions using their
            # immutable credential authority. New admissions use the epoch;
            # cleaned bindings were handled above and cannot be resurrected.
            if prior is not None:
                retained = []
                for item in acquired:
                    recorded_ref = prior.providerLeases.get(item.slot, {}).get(
                        "credentialRuntimeRef"
                    )
                    # Only the same persisted binding can retain an older
                    # credential identity. A new/reset binding never adopts
                    # another attempt's authority or its cleanup tombstone.
                    for candidate in (
                        item,
                        replace(item, admission_run_id=None),
                        replace(item, admission_run_id=None, admission_epoch=0),
                    ):
                        if (
                            recorded_ref
                            == credential_runtime_identity(
                                candidate, materializers[item.slot]
                            )[0]
                        ):
                            item = candidate
                            break
                    retained.append(item)
                acquired = tuple(retained)
            provider_authority = {
                item.slot: {
                    **item.runtime_binding_value(
                        credential_runtime_ref=credential_runtime_identity(
                            item, materializers[item.slot]
                        )[0]
                    ),
                    "materializerRef": materializers[item.slot],
                }
                for item in acquired
            }
            if prior is not None:
                for slot, authority in provider_authority.items():
                    recorded = prior.providerLeases.get(slot, {})
                    if recorded.get("leaseFencingGeneration") is None:
                        # Resume retained unfenced projections without inventing
                        # historical grant proof. New admissions record the
                        # inspected fence; retained rows remain chat read-only.
                        if "leaseFencingGeneration" in recorded:
                            authority["leaseFencingGeneration"] = None
                        else:
                            authority.pop("leaseFencingGeneration", None)
            owner = self._execution_owner() if self._execution_owner else None
            initial_phases = {"owner": owner} if owner else None
            # Acquired generations and their durable owner are recorded together
            # before SecretRef resolution or host launch.
            binding = await self._runtime_bindings.create_initial(
                execution_plan_ref=plan.planRef,
                idempotency_key=request.idempotency_key,
                provider_leases=provider_authority,
                admission_epoch=admission_epoch(request),
                initial_phase_results=initial_phases,
            )
            if binding.state is RuntimeBindingState.cleaned:
                # A completed binding is immutable. A duplicate execution must
                # use the already-published workflow result, never recreate its
                # released host or credential state.
                await self._provider_leases.release_all(acquired)
                acquired = ()
                return await self._reconcile_finalization(request, binding)
            if owner and "owner" not in (binding.phaseResults or {}):
                owner_sink = RuntimeBindingSessionAuthoritySink(self._runtime_bindings, binding)
                await owner_sink.record_phase("owner", owner)
                binding = owner_sink.binding
            from moonmind.omnigent.runtime_context import record_runtime_context_authority

            binding = await record_runtime_context_authority(
                request=request,
                plan=plan,
                binding=binding,
                store=self._runtime_bindings,
            )
            if binding.state in {
                RuntimeBindingState.host_allocating,
                RuntimeBindingState.host_ready,
                RuntimeBindingState.session_creating,
                RuntimeBindingState.session_active,
                RuntimeBindingState.draining,
                RuntimeBindingState.cleanup_pending,
                RuntimeBindingState.failed,
            }:
                (
                    credential_handles,
                    host_lease,
                    host_context,
                ) = await self._bound_cleanup_resources(binding)
                if binding.state in {
                    RuntimeBindingState.host_ready,
                    RuntimeBindingState.session_creating,
                    RuntimeBindingState.session_active,
                }:
                    request = await self._bind_request_inputs(request)
                    await self._validate_bound_host_identity(
                        plan=plan,
                        host_context=host_context,
                    )
                    # A resume launches no host and reports its own cleanup
                    # outcome, so this lifecycle must not add a second cleanup
                    # outcome or a launch-readiness failure when the resumed
                    # session raises through here.
                    resume_owns_terminal_outcome = True
                    return await self._resume_attested_host(
                        request=request,
                        plan=plan,
                        binding=binding,
                        host_lease=host_lease,
                        host_context=host_context,
                        credential_handles=credential_handles,
                        acquired=acquired,
                    )
                if (
                    binding.state is RuntimeBindingState.host_allocating
                    and not binding.omnigentSessionId
                    and admission_epoch(request) > 0
                ):
                    # This phase precedes provider-session creation. Persist the
                    # interrupted admission before cleanup so a lost cleanup
                    # acknowledgement can recover the same control result.
                    sink = RuntimeBindingSessionAuthoritySink(
                        self._runtime_bindings, binding
                    )
                    await sink.record_phase(
                        "interruptedAdmission",
                        {
                            "admissionEpoch": admission_epoch(request),
                        },
                    )
                    binding = sink.binding
                raise HarnessPlatformError(
                    "an interrupted generic host allocation requires fenced cleanup",
                    code=HarnessPlatformFailure.OMNIGENT_CLEANUP_DEFERRED,
                )

            request = await self._bind_request_inputs(request)
            host_started_at = time.monotonic()
            host_class, launch_policy = await self._resolve_host(plan, request=request)
            async def codex_file_seed_receipt(**arguments):
                nonlocal binding
                binding, seeds = await self._codex_file_seed_receipt(
                    request=request, plan=plan, binding=binding, **arguments,
                )
                return seeds

            # Even a failed usage read can change OAuth home permissions.
            # Let the materializer restore private modes before host attestation.
            await self._capture_account_usage(
                acquired, phase="session_start", binding=binding
            )
            credential_handles = await self._credentials.materialize_all(
                request=request,
                plan=plan,
                acquired_leases=acquired,
                writer_image_ref=host_class.imageRef,
                codex_file_seed_receipt=codex_file_seed_receipt,
            )
            by_runtime_ref = {
                (handle.providerLeaseRef, handle.materializerRef): handle
                for handle in credential_handles
            }
            credential_map = {
                item.slot: by_runtime_ref[
                    (item.provider_lease_ref, materializers[item.slot])
                ].model_dump(by_alias=True, mode="json")
                for item in acquired
            }
            cleanup_authorities: list[str | dict[str, Any]] = [
                {
                    "kind": "credential",
                    "credentialRuntimeRef": handle.credentialRuntimeRef,
                    "cleanupRef": handle.cleanupRef,
                }
                for handle in credential_handles
            ]
            binding = await self._update_binding(
                binding,
                state=RuntimeBindingState.credentials_materialized,
                updates={
                    "credentialRuntimeHandles": credential_map,
                    "cleanupAuthorityRefs": cleanup_authorities,
                },
            )

            async def record_prepared(authority: dict[str, Any]) -> None:
                nonlocal binding
                assert binding is not None
                cleanup = list(binding.cleanupAuthorityRefs)
                if authority not in cleanup:
                    cleanup.append(authority)
                binding = await self._update_binding(
                    binding, updates={"cleanupAuthorityRefs": cleanup}
                )

            github_projection_reservation = None
            if "gh" in plan.payload.resolvedTools.get(
                "tools", []
            ) and plan.payload.resolvedTools.get("repositoryAccess", {}).get(
                "collaboration"
            ):
                from moonmind.omnigent.runtime_bindings import reserve_github_projection

                binding, github_projection_reservation = (
                    await reserve_github_projection(self._runtime_bindings, binding)
                )

            async def verify_github_projection() -> None:
                from moonmind.omnigent.runtime_bindings import (
                    validate_github_projection,
                )

                await validate_github_projection(
                    self._runtime_bindings,
                    binding.bindingId,
                    github_projection_reservation,
                )

            prepared = await self._host_runtime.prepare(
                request=request,
                plan=plan,
                host_class=host_class,
                launch_policy=launch_policy,
                repository_owner_ref=f"{binding.bindingId}:{binding.fencingGeneration}",
                authority_sink=record_prepared,
                github_projection_reservation=github_projection_reservation,
                github_projection_verifier=verify_github_projection,
            )
            await self._assert_host_capacity_admits()
            binding = await self._update_binding(
                binding, state=RuntimeBindingState.host_allocating
            )
            host_lease = await self._host_leases.acquire(
                execution_plan_ref=plan.planRef,
                runtime_binding_id=binding.bindingId,
                host_class_ref=host_class.ref,
                launch_policy_ref=launch_policy.ref,
                harness_id=plan.payload.harnessId,
                harness_implementation_ref=plan.payload.harnessImplementationRef,
                provider_profile_refs=tuple(
                    sorted({item.provider_profile_ref for item in acquired})
                ),
                # The trusted Launch Policy's explicit limits travel with the
                # allocation for audit, in the same transaction that counts
                # the hosts. They are ceilings enforced by Docker, never pool
                # selections.
                resource_limits=launch_policy.limits,
                ttl_seconds=int(launch_policy.limits["timeoutSeconds"]) + 900,
            )
            binding = await self._update_binding(
                binding,
                updates={
                    "hostBindingRef": host_lease.bindingRef,
                    "hostLeaseRef": host_lease.leaseRef,
                    "hostLeaseGeneration": host_lease.generation,
                },
            )

            async def record_host_launch(authority: dict[str, Any]) -> None:
                nonlocal binding, host_lease
                assert binding is not None and host_lease is not None
                cleanup = list(binding.cleanupAuthorityRefs)
                if authority not in cleanup:
                    cleanup.append(authority)
                binding = await self._update_binding(
                    binding, updates={"cleanupAuthorityRefs": cleanup}
                )
                host_lease = await self._host_leases.record_launch(
                    host_lease.leaseRef,
                    expected_generation=host_lease.generation,
                    cleanup_handle=authority,
                )

            host_context = await self._host_runtime.realize(
                request=request,
                plan=plan,
                runtime_binding_id=binding.bindingId,
                host_lease_ref=host_lease.leaseRef,
                host_lease_generation=host_lease.launchGeneration,
                host_class=host_class,
                launch_policy=launch_policy,
                prepared=prepared,
                credential_handles=[
                    handle.model_dump(by_alias=True, mode="json")
                    for handle in credential_handles
                ],
                authority_sink=record_host_launch,
            )
            # Recorded for a resumed host, which keeps its launch's limit.
            host_context = {
                **host_context,
                "captureRetentionCeilingDays": launch_policy.capture.get(
                    "retentionDays"
                ),
            }
            # A resumed host re-issues its gh projection with the writer it
            # launched with, without re-resolving current host defaults.
            github_projection_renewal = (
                {
                    "writerImageRef": host_class.imageRef,
                    "expectedOmnigentVersion": str(host_class.omnigentVersion or ""),
                    "runtimeUid": int(host_class.runtime.get("uid", 1000)),
                    "runtimeGid": int(host_class.runtime.get("gid", 1000)),
                }
                if prepared.github_credential_attachment is not None
                else None
            )
            ready_authority = {
                **next(
                    (
                        item
                        for item in binding.cleanupAuthorityRefs
                        if isinstance(item, dict)
                        and item.get("kind") == "host"
                        and item.get("hostLeaseRef") == host_lease.leaseRef
                    ),
                    {},
                ),
                "kind": "host",
                "containerName": host_context["containerName"],
                "stateVolumeRef": host_context["stateVolumeRef"],
                "controlVolumeRef": host_context.get("controlVolumeRef"),
                "launchGeneration": host_lease.launchGeneration,
                "captureRetentionCeilingDays": host_context[
                    "captureRetentionCeilingDays"
                ],
                "materializedInputPaths": dict(
                    host_context.get("materializedInputPaths") or {}
                ),
                **(
                    {"capabilityRenewal": host_context["capabilityRenewal"]}
                    if host_context.get("capabilityRenewal")
                    else {}
                ),
                **(
                    {"githubProjectionRenewal": github_projection_renewal}
                    if github_projection_renewal is not None
                    else {}
                ),
            }
            binding = await self._update_binding(
                binding,
                updates={
                    "cleanupAuthorityRefs": [
                        item
                        for item in binding.cleanupAuthorityRefs
                        if not (
                            isinstance(item, dict)
                            and item.get("kind") == "host"
                            and item.get("hostLeaseRef") == host_lease.leaseRef
                        )
                    ]
                    + [ready_authority]
                },
            )
            host_lease = await self._host_leases.mark_ready(
                host_lease.leaseRef,
                expected_generation=host_lease.generation,
                omnigent_host_id=str(host_context["omnigentHostId"]),
                cleanup_handle=ready_authority,
            )
            attestations = {
                key: str(value)
                for key, value in host_context.items()
                if key.endswith("AttestationRef") and value
            }
            binding = await self._update_binding(
                binding,
                state=RuntimeBindingState.host_ready,
                updates={
                    "omnigentHostId": host_context["omnigentHostId"],
                    "hostLeaseGeneration": host_lease.generation,
                    "attestationRefs": attestations,
                },
            )
            # An attested, ready host is the objective launch evidence; a
            # process start or a realize() return alone is not.
            control_plane_metrics.record_safely(
                control_plane_metrics.record_host_latency,
                harness_id=harness_id,
                latency_seconds=time.monotonic() - host_started_at,
            )
            control_plane_metrics.record_safely(
                control_plane_metrics.record_migration_launch_readiness,
                harness_id=harness_id,
                ready=True,
            )
            launch_readiness_recorded = True
            binding = await self._update_binding(
                binding, state=RuntimeBindingState.session_creating
            )
            sink = RuntimeBindingSessionAuthoritySink(self._runtime_bindings, binding)
            first_turn_started = time.monotonic()
            try:
                result = await self._drive_session(
                    request=self._bind_exact_host(request, plan, host_context, binding),
                    sink=sink,
                    host_lease=host_lease,
                    plan=plan,
                    capability_renewal=self._capability_renewal_schedule(
                        request=request,
                        plan=plan,
                        host_lease_ref=host_lease.leaseRef,
                        host_context=host_context,
                        renew_first=False,
                    ),
                    github_renewal=self._github_projection_renewal(
                        request=request,
                        plan=plan,
                        sink=sink,
                        settings=github_projection_renewal,
                        expires_at=prepared.github_issuance_expires_at,
                        renew_first=False,
                    ),
                )
            finally:
                binding = sink.binding
                # This lifecycle creates the canonical session, so the driven
                # turn is its first turn. A resumed host reports its own turns
                # through the canonical turn boundary instead.
                control_plane_metrics.record_safely(
                    control_plane_metrics.record_first_turn_latency,
                    harness_id=harness_id,
                    latency_seconds=time.monotonic() - first_turn_started,
                )
            result = result.model_copy(
                update={
                    "metadata": {
                        **(result.metadata or {}),
                        "executionPlanRef": plan.planRef,
                        "runtimeBindingRef": binding.bindingId,
                        "supportCombinationIdentity": execution_support_identity(
                            plan
                        ),
                    }
                }
            )
            binding = await self._update_binding(
                binding,
                updates={
                    "terminalResult": result.model_dump(
                        by_alias=True, mode="json", exclude_none=True
                    )
                },
            )
        except BaseException as exc:
            primary_error = exc

        if isinstance(primary_error, asyncio.CancelledError) and binding is not None:
            from moonmind.omnigent.activity_ownership import delivery_was_revoked

            if delivery_was_revoked():
                # No teardown by a revoked delivery. The retry reuses the
                # recorded host/session under the same admission generation.
                raise primary_error

        if not launch_readiness_recorded and not resume_owns_terminal_outcome:
            # Only a launch that never reached an attested ready host is a
            # launch-readiness failure; a session that failed afterwards is not.
            control_plane_metrics.record_safely(
                control_plane_metrics.record_migration_launch_readiness,
                harness_id=harness_id,
                ready=False if primary_error is not None else None,
            )

        # Publish the only surviving startup logs before another cleanup owner,
        # lease CAS, or Docker outage can prevent cleanup from reaching them.
        prior_host_evidence = await self._publish_host_logs(
            request, getattr(primary_error, "host_cleanup_evidence", None)
        )
        if binding is not None:
            try:
                binding, host_lease = await self._cleanup(
                    request=request,
                    binding=binding,
                    host_lease=host_lease,
                    host_context=host_context,
                    prepared=prepared,
                    credential_handles=credential_handles,
                    acquired=acquired,
                    # A host that failed registration or attestation was already
                    # removed by the runtime; its cleanup evidence (host log
                    # tail included) travels on the failure.
                    prior_host_evidence=prior_host_evidence,
                )
            except BaseException as exc:
                cleanup_error = exc
                binding = await self._record_cleanup_failure(binding, exc)
            storage_result = await self._artifact_storage_result(
                plan, binding, primary_error
            )
            if storage_result is not None:
                binding, result = storage_result
                primary_error = None
            if primary_error is None:
                result, binding, cleanup_error = (
                    await self._fence_successor_on_predecessor_stop(
                        request=request,
                        result=result,
                        binding=binding,
                        cleanup_error=cleanup_error,
                        acquired=acquired,
                    )
                )
        elif acquired:
            try:
                await self._provider_leases.release_all(acquired)
            except BaseException as exc:
                cleanup_error = exc
                logger.warning(
                    "Releasing provider leases of a generic host execution "
                    "without a runtime binding failed (%s)",
                    cleanup_failure_code(exc),
                    exc_info=exc,
                )

        if (binding is not None or acquired) and not resume_owns_terminal_outcome:
            # An execution that never held a resource has no cleanup outcome to
            # report; counting it as clean would inflate the operator view.
            self._record_cleanup_outcome(
                harness_id=harness_id,
                primary_error=primary_error,
                cleanup_error=cleanup_error,
                binding=binding,
            )

        if (
            primary_error is not None
            and cleanup_error is None
            and binding is not None
            and (
                str(getattr(primary_error, "code", ""))
                == HarnessPlatformFailure.OMNIGENT_PROVIDER_LEASE_UNAVAILABLE.value
                or artifact_storage_outage(primary_error) is not None
            )
            and binding.state is RuntimeBindingState.cleaned
            and _records_completed_compute(binding)
        ):
            # Re-admission or a successor Step Execution would repeat a provider
            # turn that already completed. Its durable receipts finish only the
            # unfinished save, publication, or reporting without a provider.
            return await self._reconcile_finalization(request, binding)
        if primary_error is not None and cleanup_error is None and binding is not None:
            recovery = await self._interrupted_admission_result(request, binding)
            if recovery is not None:
                return recovery
        if primary_error is not None:
            raise primary_error
        if result is None:
            raise HarnessPlatformError(
                "generic Omnigent execution ended without a terminal result",
                code=HarnessPlatformFailure.OMNIGENT_GENERIC_DISPATCH_FAILED,
            )
        # A failed cleanup was logged and recorded on the binding, which stays
        # cleanup_pending for the janitor; it does not overwrite an objectively
        # completed provider turn.
        return result

    async def _artifact_storage_result(
        self,
        plan: OmnigentExecutionPlanEnvelope,
        binding: StableRuntimeBinding,
        primary_error: BaseException | None,
    ) -> tuple[StableRuntimeBinding, AgentRunResult] | None:
        """Turn an attempt stopped by artifact storage into a step restart.

        Cleanup has already saved the workspace or kept its unsaved copy, so
        the work survives this attempt. The successor Step Execution resumes
        from it under the existing predecessor-stop fence. A finished provider
        turn is never restarted: its recorded finalization resumes instead.
        """

        from moonmind.omnigent.attempt_completion import (
            artifact_storage_unavailable_result,
        )

        if not isinstance(primary_error, Exception) or _records_completed_compute(
            binding
        ):
            return None
        failure = artifact_storage_outage(primary_error)
        if failure is None:
            return None
        result = artifact_storage_unavailable_result(
            failure,
            phases=binding.phaseResults,
            metadata={
                "executionPlanRef": plan.planRef,
                "runtimeBindingRef": binding.bindingId,
                "supportCombinationIdentity": execution_support_identity(plan),
            },
        )
        binding = await self._update_binding(
            binding,
            updates={
                "terminalResult": result.model_dump(
                    by_alias=True, mode="json", exclude_none=True
                )
            },
        )
        return binding, result

    async def _record_cleanup_failure(
        self, binding: StableRuntimeBinding, exc: BaseException
    ) -> StableRuntimeBinding:
        """Log a failed cleanup with its original exception and keep its code.

        The binding stays ``cleanup_pending`` for the janitor. Its recorded
        ``failureCode`` names why the host is still held, for example while
        the next step waits on generic host capacity.
        """

        code = cleanup_failure_code(exc)
        logger.warning(
            "Cleanup of generic host runtime binding %s failed (%s); "
            "the janitor keeps it",
            binding.bindingId,
            code,
            exc_info=exc,
        )
        recorded = await record_cleanup_failure(
            self._runtime_bindings,
            binding.bindingId,
            code,
            fencing_generation=binding.fencingGeneration,
        )
        return recorded or binding

    def _record_cleanup_outcome(
        self,
        *,
        harness_id: str,
        primary_error: BaseException | None,
        cleanup_error: BaseException | None,
        binding: StableRuntimeBinding | None,
    ) -> None:
        """Report one terminal cleanup outcome for the migration view.

        Both terminal lifecycles -- a fresh launch and an attested resume --
        report through here, so a resumed execution is not silently missing from
        the operator's cleanup outcomes.
        """

        control_plane_metrics.record_safely(
            control_plane_metrics.record_cleanup_outcome,
            harness_id=harness_id,
            cleanup_outcome=_cleanup_outcome_label(
                cancelled=isinstance(primary_error, asyncio.CancelledError),
                released=(
                    cleanup_error is None
                    and (
                        binding is None
                        or binding.state is RuntimeBindingState.cleaned
                    )
                ),
            ),
        )

    async def _validate_bound_host_identity(
        self,
        *,
        plan: OmnigentExecutionPlanEnvelope,
        host_context: dict[str, Any] | None,
    ) -> None:
        """Validate a continuation against its immutable host attestation."""

        if plan.payload.hostImageRef is None:
            return
        attestation_ref = str(
            (host_context or {}).get("hostHarnessAttestationRef") or ""
        ).strip()
        if self._artifacts is None or not attestation_ref:
            raise HarnessPlatformError(
                "attested host retry authority is incomplete",
                code=HarnessPlatformFailure.OMNIGENT_RUNTIME_BINDING_CONFLICT,
            )
        try:
            evidence = json.loads(await self._artifacts.read_bytes(attestation_ref))
        except Exception as exc:  # noqa: BLE001 - normalize artifact boundary failures
            raise HarnessPlatformError(
                "attested host retry evidence is unavailable or invalid",
                code=HarnessPlatformFailure.OMNIGENT_RUNTIME_BINDING_CONFLICT,
            ) from exc
        expected = {
            "imageRef": plan.payload.hostImageRef,
            "architecture": plan.payload.hostArchitecture,
            "omnigentBuildDigest": plan.payload.omnigentHostBuildDigest,
            "harnessId": plan.payload.harnessId,
            "harnessImplementationRef": plan.payload.harnessImplementationRef,
            "omnigentHostId": str(
                (host_context or {}).get("omnigentHostId") or ""
            ),
        }
        if not isinstance(evidence, dict):
            raise HarnessPlatformError(
                "attested host retry identity conflicts with the execution plan",
                code=HarnessPlatformFailure.OMNIGENT_RUNTIME_BINDING_CONFLICT,
            )
        mismatches = [
            key
            for key, value in expected.items()
            if str(evidence.get(key) or "") != str(value or "")
        ]
        if mismatches:
            # Rebuilt images change digests and build labels. Excuse
            # same-repository image drift so in-flight retries survive app
            # updates, and excuse build drift only alongside such image drift
            # (a lone build mismatch against the expected image is corruption,
            # not a rebuild). Different repositories, architectures,
            # harnesses, or host IDs still fail.
            try:
                from moonmind.omnigent.host_image_drift import (
                    is_compatible_image_drift,
                )

                image_drifted = "imageRef" in mismatches and bool(
                    is_compatible_image_drift(
                        expected["imageRef"], evidence.get("imageRef")
                    )
                )
            except Exception:
                image_drifted = False
            excusable = {"imageRef", "omnigentBuildDigest"}
            build_only_mismatch = mismatches == ["omnigentBuildDigest"]
            if not (
                set(mismatches) <= excusable
                and ("imageRef" not in mismatches or image_drifted)
                and ("omnigentBuildDigest" not in mismatches or image_drifted)
                and not build_only_mismatch
            ):
                raise HarnessPlatformError(
                    "attested host retry identity conflicts with the execution plan",
                    code=HarnessPlatformFailure.OMNIGENT_RUNTIME_BINDING_CONFLICT,
                )

    async def _bound_cleanup_resources(
        self, binding: StableRuntimeBinding
    ) -> tuple[tuple[CredentialRuntimeHandle, ...], Any | None, dict[str, Any] | None]:
        """Load what a persisted binding needs to resume or clean up."""

        credential_handles = await self._credentials.load_cleanup_handles(
            binding.providerLeases, binding.credentialRuntimeHandles
        )
        host_lease = (
            await self._host_leases.get(binding.hostLeaseRef)
            if binding.hostLeaseRef
            else None
        )
        host_context = self._persisted_host_context(binding, host_lease)
        if host_context is not None:
            from moonmind.provider_profiles.claude_configuration import (
                claude_denied_tools_from_handles,
                claude_process_home_from_handles,
            )

            # Ready-host receipts predate this projection. Rebuild it from the
            # validated immutable credential handles, never from a live Profile.
            handles = [
                handle.model_dump(by_alias=True, mode="json")
                for handle in credential_handles
            ]
            rules = claude_denied_tools_from_handles(handles)
            process_home, _ = claude_process_home_from_handles(handles)
            recorded_home = host_context.get("processHome")
            if recorded_home is not None and recorded_home != process_home:
                raise ValueError(
                    "ready host process HOME differs from its credential authority"
                )
            if process_home:
                host_context["processHome"] = process_home
            recorded = host_context.get("claudeDeniedTools")
            if recorded is not None and recorded != rules:
                raise ValueError(
                    "ready host Claude denies differ from its credential authority"
                )
            if rules:
                host_context["claudeDeniedTools"] = list(rules)
        return credential_handles, host_lease, host_context

    async def _predecessor_host_stopped(
        self, binding: StableRuntimeBinding
    ) -> tuple[StableRuntimeBinding, Any | None, bool]:
        """Whether this attempt's host lease records a confirmed removal."""

        current = await self._runtime_bindings.get(binding.bindingId) or binding
        host_lease = (
            await self._host_leases.get(current.hostLeaseRef)
            if current.hostLeaseRef
            else None
        )
        return (
            current,
            host_lease,
            host_lease is None or (host_lease.status == "cleaned"),
        )

    async def _fence_successor_on_predecessor_stop(
        self,
        *,
        request: AgentExecutionRequest,
        result: AgentRunResult | None,
        binding: StableRuntimeBinding,
        cleanup_error: BaseException | None,
        acquired: tuple[Any, ...],
    ) -> tuple[AgentRunResult | None, StableRuntimeBinding, BaseException | None]:
        """License a successor Step Execution only after this host is gone.

        ``retry_step_execution`` starts a new attempt on another host. A lost
        heartbeat or offline projection does not stop a process that may still
        hold workspace, credential, or repository access, so an unacknowledged
        stop is resumed here within bounds instead of running beside it. Other
        cleanup trouble after a confirmed removal does not block the successor.
        If the stop stays unconfirmed, the attempt reports that it could not
        establish exclusive successor authority and the janitor keeps the
        durable cleanup.
        """

        if (
            cleanup_error is None
            or result is None
            or result.retry_recommendation != "retry_step_execution"
        ):
            return result, binding, cleanup_error
        binding, host_lease, stopped = await self._predecessor_host_stopped(binding)
        for delay in _PREDECESSOR_STOP_RETRY_DELAYS_SECONDS:
            if stopped:
                return result, binding, cleanup_error
            await asyncio.sleep(delay)
            try:
                (
                    credential_handles,
                    host_lease,
                    host_context,
                ) = await self._bound_cleanup_resources(binding)
                binding, host_lease = await self._cleanup(
                    request=request,
                    binding=binding,
                    host_lease=host_lease,
                    host_context=host_context,
                    prepared=None,
                    credential_handles=credential_handles,
                    acquired=acquired,
                )
                cleanup_error = None
            except Exception as exc:
                cleanup_error = exc
                binding = await self._record_cleanup_failure(binding, exc)
            binding, host_lease, stopped = await self._predecessor_host_stopped(binding)
        if stopped:
            return result, binding, cleanup_error
        blocked = {
            "reason": "predecessor_host_stop_unconfirmed",
            "hostLeaseRef": getattr(host_lease, "leaseRef", None),
            "errorCode": str(
                getattr(cleanup_error, "code", "") or type(cleanup_error).__name__
            ),
        }
        result = result.model_copy(
            update={
                "retry_recommendation": "do_not_retry",
                "summary": (
                    f"{result.summary} The interrupted host's stop was not "
                    "confirmed, so no successor attempt was started beside it."
                ),
                "metadata": {**(result.metadata or {}), "successorBlocked": blocked},
            }
        )
        try:
            # The provider's terminal result stays immutable; this receipt
            # records why it licensed no successor.
            sink = RuntimeBindingSessionAuthoritySink(self._runtime_bindings, binding)
            await sink.record_phase("successorBlocked", blocked)
            binding = sink.binding
        except Exception:
            logger.warning(
                "Could not record the blocked successor on binding %s",
                binding.bindingId,
                exc_info=True,
            )
        return result, binding, cleanup_error

    @staticmethod
    def _persisted_host_context(
        binding: StableRuntimeBinding,
        host_lease: Any | None,
    ) -> dict[str, Any] | None:
        cleanup = host_lease.cleanupHandle if host_lease is not None else None
        if not isinstance(cleanup, dict) or not binding.omnigentHostId:
            return None
        return {
            **cleanup,
            "omnigentHostId": binding.omnigentHostId,
            "hostId": binding.omnigentHostId,
            "workspacePath": "/workspaces/run",
            **dict(binding.attestationRefs),
        }

    async def _resume_attested_host(
        self,
        *,
        request: AgentExecutionRequest,
        plan: OmnigentExecutionPlanEnvelope,
        binding: StableRuntimeBinding,
        host_lease: Any | None,
        host_context: dict[str, Any] | None,
        credential_handles: tuple[CredentialRuntimeHandle, ...],
        acquired: tuple[Any, ...],
    ) -> AgentRunResult:
        if host_lease is None or host_context is None:
            raise HarnessPlatformError(
                "attested host retry authority is incomplete",
                code=HarnessPlatformFailure.OMNIGENT_RUNTIME_BINDING_CONFLICT,
            )
        primary_error: BaseException | None = None
        result: AgentRunResult | None = None
        current = binding
        try:
            if current.terminalResult is not None:
                result = AgentRunResult.model_validate(current.terminalResult)
            elif current.state is RuntimeBindingState.host_ready:
                current = await self._update_binding(
                    current, state=RuntimeBindingState.session_creating
                )
            if result is None:
                sink = RuntimeBindingSessionAuthoritySink(
                    self._runtime_bindings, current
                )
                try:
                    result = await self._drive_session(
                        request=self._bind_exact_host(
                            request, plan, host_context, current
                        ),
                        sink=sink,
                        host_lease=host_lease,
                        plan=plan,
                        # A retry cannot tell how much of the launched
                        # capability lifetime remains, so renew at once.
                        capability_renewal=self._capability_renewal_schedule(
                            request=request,
                            plan=plan,
                            host_lease_ref=host_lease.leaseRef,
                            host_context=host_context,
                            renew_first=True,
                        ),
                        # Nor how long its gh issuance has left.
                        github_renewal=self._github_projection_renewal(
                            request=request,
                            plan=plan,
                            sink=sink,
                            settings=host_context.get("githubProjectionRenewal"),
                            expires_at=None,
                            renew_first=True,
                        ),
                    )
                finally:
                    current = sink.binding
                result = result.model_copy(
                    update={
                        "metadata": {
                            **(result.metadata or {}),
                            "executionPlanRef": plan.planRef,
                            "runtimeBindingRef": sink.binding.bindingId,
                            "supportCombinationIdentity": (
                                execution_support_identity(plan)
                            ),
                        }
                    }
                )
                current = await self._update_binding(
                    current,
                    updates={
                        "terminalResult": result.model_dump(
                            by_alias=True, mode="json", exclude_none=True
                        )
                    },
                )
        except (Exception, asyncio.CancelledError) as exc:
            # Primary boundary captures failures and cancellation for outcome
            # recording; the error is re-raised after cleanup below.
            primary_error = exc
        if isinstance(primary_error, asyncio.CancelledError):
            from moonmind.omnigent.activity_ownership import delivery_was_revoked

            if delivery_was_revoked():
                raise primary_error
        cleanup_error: BaseException | None = None
        try:
            current, _host_lease = await self._cleanup(
                request=request,
                binding=current,
                host_lease=host_lease,
                host_context=host_context,
                prepared=None,
                credential_handles=credential_handles,
                acquired=acquired,
            )
        except (Exception, asyncio.CancelledError) as exc:
            # Cleanup authority remains durable for janitor retry. Preserve the
            # primary provider boundary result when one exists.
            cleanup_error = exc
            current = await self._record_cleanup_failure(current, exc)
        if primary_error is None:
            result, current, cleanup_error = (
                await self._fence_successor_on_predecessor_stop(
                    request=request,
                    result=result,
                    binding=current,
                    cleanup_error=cleanup_error,
                    acquired=acquired,
                )
            )
        self._record_cleanup_outcome(
            harness_id=plan.payload.harnessId,
            primary_error=primary_error,
            cleanup_error=cleanup_error,
            binding=current,
        )
        if primary_error is not None:
            raise primary_error
        if result is None:
            raise HarnessPlatformError(
                "generic Omnigent retry ended without a terminal result",
                code=HarnessPlatformFailure.OMNIGENT_GENERIC_DISPATCH_FAILED,
            )
        return result

    async def _publish_repository(
        self,
        request: AgentExecutionRequest,
        result: AgentRunResult,
    ) -> AgentRunResult:
        """Publish before cleanup releases the authoritative workspace host."""

        parameters = request.parameters if isinstance(request.parameters, dict) else {}
        publish_mode = str(parameters.get("publishMode") or "none").strip().lower()
        if publish_mode not in {"branch", "pr"}:
            return result
        workflow_id, step_execution_id = _execution_identity(request)
        publication = await self._workspace_publisher.publish_request_workspace(
            request=request,
            current_workflow_id=workflow_id,
            current_step_execution_id=step_execution_id,
        )
        push_status = str(publication.get("push_status") or "").strip().lower()
        # ``no_commits`` is a canonical terminal publication outcome, not a
        # dispatch failure. The publisher already proved the unchanged workspace
        # head is retained in the authored remote base, so no work was lost. The
        # durable workflow owns whether a step without commits satisfies its
        # publish contract -- exactly as it does for the managed-runtime push
        # boundary. Failing here instead strands workflow-owned side effects
        # (issue transitions, agent-created pull requests) behind an
        # unretryable provider error.
        if push_status not in {"pushed", "no_commits"}:
            raise HarnessPlatformError(
                "generic Omnigent execution produced no publishable repository output",
                code="OMNIGENT_REPOSITORY_OUTPUT_MISSING",
            )
        evidence = AcceptedRepositoryEvidence(
            pushStatus=push_status,
            branch=publication.get("push_branch"),
            baseBranch=publication.get("push_base_branch"),
            headSha=publication.get("push_head_sha"),
            commitsAheadOfBase=publication.get("push_commit_count"),
            repositoryChanged=push_status == "pushed",
            remoteVerified=publication.get("remote_verified"),
            authority="omnigent.generic_host_execution",
        )
        return result.model_copy(
            update={
                "publication_state": (
                    "published" if push_status == "pushed" else "not_published"
                ),
                "metadata": {
                    **dict(result.metadata or {}),
                    **dict(publication),
                    "acceptedRepositoryEvidence": evidence.model_dump(
                        mode="json", by_alias=True, exclude_none=True
                    ),
                },
            }
        )

    async def _reconcile_finalization(self, request, binding):
        """An interrupted save/publish resumes without a host or provider turn."""
        async with self._runtime_bindings.finalization(binding.bindingId) as current:
            return await self._reconcile_owned_finalization(request, current)

    async def _reconcile_owned_finalization(self, request, binding):
        from moonmind.omnigent.attempt_completion import recorded_attempt_result
        phases = binding.phaseResults or {}
        if binding.terminalResult is not None or "publication" in phases:
            return recorded_attempt_result(binding)
        recovery = await self._interrupted_admission_result(request, binding)
        if recovery is not None:
            return recovery
        compute = phases.get("compute")
        workspace = phases.get("workspace")
        if workspace is None or (compute is None and not any(key.startswith("turn:") for key in phases)):
            result = recorded_attempt_result(binding)
            if result is not None:
                return result
            raise HarnessPlatformError("cleaned generic execution has no durable terminal result", code=HarnessPlatformFailure.OMNIGENT_RUNTIME_BINDING_CONFLICT)
        bound = request.model_copy(update={"workspace_spec": {
            **request.workspace_spec, "workspaceLocator": workspace["workspaceSpec"]["workspaceLocator"],
        }})
        sink = RuntimeBindingSessionAuthoritySink(self._runtime_bindings, binding)
        if phases.get("saved", {}).get("checkpointRef"):
            restored = await self._workspace_publisher.restore_saved_request_workspace(bound, phases["saved"])
            if restored is not None:
                await sink.record_phase("restoration", restored)
        if compute is None:
            result = await complete_skill_turns(
                request=bound, sink=sink, driver=None,
                inspect_terminal=self._inspect_terminal, recorded_turns_only=True,
            )
            compute = result.model_dump(by_alias=True, mode="json", exclude_none=True)
            await sink.record_phase("compute", compute)
        return await self._finish_owned_execution(bound, sink, AgentRunResult.model_validate(compute))

    async def _interrupted_admission_result(self, request, binding):
        """Issue readmission authority only after fenced, pre-session cleanup."""
        interrupted = (binding.phaseResults or {}).get("interruptedAdmission")
        settlement = (binding.phaseResults or {}).get("cleanupSettlement", {})
        capacity = request.admitted_provider_capacity
        cleanup_ref = binding.attestationRefs.get("cleanupAttestationRef")
        if (
            binding.state is not RuntimeBindingState.cleaned
            or binding.omnigentSessionId
            or binding.terminalResult is not None
            or not isinstance(interrupted, dict)
            or settlement.get("status") not in {"completed", "not_required"}
            or capacity is None
            or capacity.admission_epoch < 1
            or interrupted.get("admissionEpoch") != capacity.admission_epoch
            or capacity.execution_plan_ref != binding.executionPlanRef
            or not cleanup_ref
        ):
            return None
        recovery = AgentAdmissionRecovery(
            executionPlanRef=binding.executionPlanRef,
            admissionEpoch=capacity.admission_epoch,
            runtimeBindingRef=binding.bindingId,
            cleanupAttestationRef=cleanup_ref,
        )
        result = AgentRunResult(
            summary="Interrupted host allocation was cleaned before provider execution; the same execution can be re-admitted.",
            failureClass="integration_error",
            providerErrorCode=HarnessPlatformFailure.OMNIGENT_CLEANUP_DEFERRED.value,
            retryRecommendation="retry_same_execution",
            metadata={
                "admissionRecovery": recovery.model_dump(mode="json", by_alias=True)
            },
        )
        await self._update_binding(
            binding,
            updates={
                "terminalResult": result.model_dump(
                    mode="json", by_alias=True, exclude_none=True
                ),
            },
        )
        return result

    async def _finish_execution(self, request, sink, result):
        async with self._runtime_bindings.finalization(sink.binding.bindingId) as current:
            await sink.refresh()
            return await self._finish_owned_execution(request, sink, result)

    async def _finish_owned_execution(self, request, sink, result):
        """Retry publication in place; a provider turn receipt is already durable."""
        phases = sink.binding.phaseResults or {}
        if "publication" in phases:
            return AgentRunResult.model_validate(phases["publication"])
        from moonmind.omnigent.runtime_context import (
            AUTHORITY_PHASE,
            runtime_context_reference,
        )

        file_seed_receipts = {
            key.removeprefix("codexFileSeeds:"): value
            for key, value in phases.items() if key.startswith("codexFileSeeds:")
        }
        if file_seed_receipts:
            seed_plan = request.omnigent_execution_plan or (
                request.step_execution.omnigent_execution_plan if request.step_execution else None
            )
            result = result.model_copy(update={"metadata": {
                **(result.metadata or {}),
                "codexFileSeedReceipts": file_seed_receipts,
                "codexFileSeedSource": {
                    "runtimeBindingRef": sink.binding.bindingId,
                    "runtimeBindingRevision": sink.binding.revision,
                    "runtimeBindingFencingGeneration": sink.binding.fencingGeneration,
                    "executionPlanRef": sink.binding.executionPlanRef,
                    **({"planArtifactRef": seed_plan.plan_artifact_ref,
                        "planDigest": seed_plan.plan_digest} if seed_plan else {}),
                },
            }})
        context_reference = runtime_context_reference(sink.binding)
        if AUTHORITY_PHASE in phases:
            # An explicit empty receipt means this context-aware attempt never
            # created a native session. It must not replace its admitted source
            # or be mistaken for a pre-upgrade result with no receipt field.
            result = result.model_copy(
                update={
                    "metadata": {
                        **(result.metadata or {}),
                        "runtimeSessionContext": context_reference,
                    }
                }
            )
        context = request.execution_budget
        if "workspace" in phases and "saved" not in phases:
            if context is not None:
                now = datetime.now(timezone.utc)
                if context.remaining_seconds(now) <= 0:
                    from moonmind.schemas.agent_runtime_models import (
                        ExecutionBudgetContext,
                    )

                    finishing = phases.get("finishing_budget")
                    context = (
                        ExecutionBudgetContext.model_validate(finishing)
                        if finishing
                        else context.begin_finishing(now)
                    )
                    if finishing is None:
                        await sink.record_phase(
                            "finishing_budget",
                            context.model_dump(mode="json", by_alias=True),
                        )
                    request.execution_budget = context
                async with asyncio.timeout(
                    context.remaining_seconds(
                        now, finishing=context.finishing_deadline is not None
                    )
                ):
                    storage_failure = await self._save_through_storage_outage(
                        request, sink
                    )
            else:
                storage_failure = await self._save_through_storage_outage(
                    request, sink
                )
            if storage_failure is not None:
                result = _storage_save_exhausted(result, storage_failure)
        saved = (sink.binding.phaseResults or {}).get("saved")
        if saved:
            result = result.model_copy(update={"metadata": {
                **(result.metadata or {}), "savedWorkspaceCheckpoint": saved, "workPreserved": True,
            }})
        if result.failure_class is None:
            from moonmind.utils.logging import redact_sensitive_text

            publish_mode = str(
                (request.parameters or {}).get("publishMode") or "none"
            ).strip().lower()
            # Only retry this unfinished boundary. The publisher reconciles
            # remote branch/PR state and verifies the exact head on every call.
            attempt = 0
            while True:
                recorded = (sink.binding.phaseResults or {}).get(
                    f"publication_failure:{attempt}"
                )
                if recorded is not None:
                    if (
                        _publication_retry_delay(
                            attempt, transient=bool(recorded.get("transient"))
                        )
                        is None
                    ):
                        result = _publication_exhausted(result, recorded, saved=saved)
                        break
                    attempt += 1
                    continue
                publication_started = False
                try:
                    if context is not None and publish_mode in {"branch", "pr"}:
                        remaining = context.remaining_seconds(
                            datetime.now(timezone.utc)
                        )
                        if remaining <= 0:
                            raise TimeoutError(
                                "logical step execution allowance exhausted"
                            )
                        async with asyncio.timeout(remaining):
                            publication_started = True
                            result = await self._publish_repository(request, result)
                    else:
                        result = await self._publish_repository(request, result)
                    break
                except TimeoutError:
                    if context is None:
                        raise
                    result = result.model_copy(
                        update={
                            "failure_class": "timed_out",
                            "objective_outcome": "failed",
                            "publication_state": (
                                "unknown" if publication_started else "not_published"
                            ),
                            "retry_disposition": "no_retry",
                            "summary": "Agent work is saved; publication did not finish within the admitted execution allowance",
                            "metadata": {
                                **result.metadata,
                                "executionBudget": context.model_dump(
                                    mode="json", by_alias=True
                                ),
                            },
                        }
                    )
                    break
                except HarnessPlatformError as exc:
                    if str(exc.code) not in {
                        "OMNIGENT_REPOSITORY_PUBLICATION_FAILED",
                        "OMNIGENT_REPOSITORY_PUBLICATION_UNVERIFIED",
                    }:
                        raise
                    message = redact_sensitive_text(str(exc))[:1024]
                    transient = exc.transient
                    failure = {
                        "code": str(exc.code),
                        "message": message,
                        "transient": transient,
                    }
                    await sink.record_phase(f"publication_failure:{attempt}", failure)
                    delay = (
                        None
                        if context is not None and not transient
                        else _publication_retry_delay(attempt, transient=transient)
                    )
                    logger.warning(
                        "Repository publication attempt %s failed "
                        "(transient=%s, retry_in_seconds=%s): %s",
                        attempt + 1,
                        transient,
                        delay,
                        message,
                    )
                    if context is not None and not transient:
                        result = result.model_copy(
                            update={
                                "failure_class": "integration_error",
                                "provider_error_code": str(exc.code),
                                "retry_disposition": "no_retry",
                                "retry_recommendation": "do_not_retry",
                                "objective_outcome": "failed",
                                "summary": message,
                            }
                        )
                        break
                    if delay is None:
                        result = _publication_exhausted(result, failure, saved=saved)
                        break
                    if context is not None:
                        delay = min(
                            delay,
                            context.remaining_seconds(datetime.now(timezone.utc)),
                        )
                    await asyncio.sleep(delay)
                    attempt += 1
        # Persist the same canonical envelope returned live, including failures
        # added during finalization, so a resumed read cannot reinterpret it.
        result = AgentRunResult.model_validate(result.model_dump(mode="json", by_alias=True))
        await sink.record_phase("publication", result.model_dump(mode="json", by_alias=True, exclude_none=True))
        return result

    async def _save_through_storage_outage(self, request, sink):
        """Save a finished turn's workspace, waiting out an artifact storage outage.

        Returns the outage once it outlasts the window; cleanup then keeps the
        unsaved workspace. The step's execution allowance bounds every wait.
        """

        attempt = 0
        while True:
            try:
                await self._save(request, sink)
                return None
            except Exception as exc:
                failure = artifact_storage_outage(exc)
                if failure is None:
                    raise
                delay = _windowed_retry_delay(
                    attempt,
                    _STORAGE_SAVE_RETRY_DELAYS_SECONDS,
                    _STORAGE_SAVE_WINDOW_SECONDS,
                )
                if delay is None:
                    return failure
                logger.warning(
                    "Workspace save waiting %ss for artifact storage (%s)",
                    delay,
                    getattr(failure, "code", type(failure).__name__),
                )
            await asyncio.sleep(delay)
            attempt += 1

    async def _save(self, request, sink):
        checkpoint = await self._workspace_publisher.save_request_workspace(request)
        await sink.record_phase("saved", checkpoint)
        if "saveDeferred" in (sink.binding.phaseResults or {}):
            # The retained local copy is no longer the only one.
            await self._workspace_publisher.release_unsaved_request_workspace(request)

    async def _ensure_saved(self, request, binding):
        async with self._runtime_bindings.finalization(binding.bindingId) as current:
            phases = current.phaseResults or {}
            if "workspace" not in phases or "saved" in phases:
                return current
            sink = RuntimeBindingSessionAuthoritySink(self._runtime_bindings, current)
            await self._save(request, sink)
            return sink.binding

    async def _save_or_retain(self, request, binding):
        """Save before release; a failed save keeps files, never capacity.

        The host is stopped and credentials and provider capacity are still
        released after confirmed consumer shutdown. The workspace volume is
        caller-owned and survives host removal, so a durable unsaved decision
        keeps that only copy from cleanup for the bounded #4017 window while
        finalization retries just the save. Without that decision recorded,
        cleanup stays pending exactly as before.
        """

        try:
            return await self._ensure_saved(request, binding)
        except Exception as exc:
            code = str(getattr(exc, "code", "") or type(exc).__name__)
            logger.warning(
                "Saving generic Omnigent workspace failed (%s); retaining it unsaved",
                code,
                exc_info=True,
            )
            retention = await self._workspace_publisher.retain_unsaved_request_workspace(
                request, reason_code=code
            )
            async with self._runtime_bindings.finalization(binding.bindingId) as current:
                phases = current.phaseResults or {}
                if "saved" in phases:
                    # The save committed although its acknowledgement failed;
                    # the workspace is no longer the only copy.
                    await self._workspace_publisher.release_unsaved_request_workspace(
                        request
                    )
                    return current
                if "saveDeferred" in phases:
                    return current
                sink = RuntimeBindingSessionAuthoritySink(self._runtime_bindings, current)
                await sink.record_phase("saveDeferred", dict(retention))
                return sink.binding

    async def _cleanup(
        self,
        *,
        request: AgentExecutionRequest,
        binding: StableRuntimeBinding,
        host_lease: Any | None,
        host_context: dict[str, Any] | None,
        prepared: Any | None,
        credential_handles: tuple[CredentialRuntimeHandle, ...],
        acquired: tuple[Any, ...],
        prior_host_evidence: Any = None,
    ) -> tuple[StableRuntimeBinding, Any | None]:
        if binding.state is RuntimeBindingState.session_active:
            binding = await self._update_binding(
                binding, state=RuntimeBindingState.draining
            )
        if binding.state not in {
            RuntimeBindingState.cleanup_pending,
            RuntimeBindingState.cleaned,
        }:
            binding = await self._update_binding(
                binding, state=RuntimeBindingState.cleanup_pending
            )
        if binding.state is RuntimeBindingState.cleaned:
            return binding, host_lease

        recorded_claim = (binding.phaseResults or {}).get("cleanupClaim")
        if recorded_claim:
            # Completion can commit before its acknowledgement is delivered.
            # Reuse this exact persisted claim: complete() rechecks its fence
            # and accepts an already-settled generation idempotently.
            cleanup_claim = CanonicalCleanupClaim(**recorded_claim)
        else:
            cleanup_claim = await self._claim_canonical_cleanup(
                await self._recovered_session_id(binding)
                or await resolve_admission_session_id(self._turn_commands, request)
            )
        if cleanup_claim is _CLEANUP_NOT_OWNED:
            # Another owner holds this session's cleanup, or an admitted turn
            # already completed it: releasing the host, credentials, or provider
            # session here would race a live owner.
            raise HarnessPlatformError(
                "canonical cleanup authority is owned by another janitor",
                code=HarnessPlatformFailure.OMNIGENT_RUNTIME_BINDING_CONFLICT,
            )
        if cleanup_claim is not None and not recorded_claim:
            binding = await self._update_binding(
                binding,
                updates={
                    "phaseResults": {
                        **(binding.phaseResults or {}),
                        "cleanupClaim": asdict(cleanup_claim),
                    },
                },
            )
        host_lease, cleanup_evidence = await self._drain_bound_session(
            binding, host_lease, host_context
        )
        if host_lease is not None and self._host_container_job_cleanup is not None:
            # The agent has stopped, so it can submit nothing more.
            try:
                cleanup_evidence["containerJobs"] = dict(
                    await self._host_container_job_cleanup(host_lease.leaseRef)
                )
            except Exception as exc:  # noqa: BLE001 - recorded, never blocks teardown
                # A job left running still ends at its own timeout; failing
                # here would also strand the host and provider capacity.
                logger.warning(
                    "Could not stop container jobs launched from host lease %s: %s",
                    host_lease.leaseRef,
                    type(exc).__name__,
                )
                cleanup_evidence["containerJobs"] = {
                    "status": "failed",
                    "errorType": type(exc).__name__,
                }
        if "host" in cleanup_evidence:
            cleanup_evidence["host"] = await self._publish_host_logs(
                request, cleanup_evidence["host"]
            )
        binding = await self._save_or_retain(request, binding)
        if host_lease is not None and host_lease.status != "cleaned":
            host_lease = await self._host_leases.claim_cleanup(
                host_lease.leaseRef, expected_generation=host_lease.generation
            )
            context = host_context or host_lease.cleanupHandle
            if context is not None:
                cleanup_evidence["host"] = await self._publish_host_logs(
                    request,
                    _carry_host_logs(
                        await self._host_runtime.cleanup(
                            host_context=context,
                            host_lease_ref=host_lease.leaseRef,
                            host_lease_generation=host_lease.launchGeneration,
                        ),
                        prior_host_evidence,
                    ),
                )
            host_lease = await self._host_leases.mark_cleaned(
                host_lease.leaseRef, expected_generation=host_lease.generation
            )
        if prepared is not None:
            await self._host_runtime.cleanup_prepared(prepared)
        else:
            await self._host_runtime.cleanup_authorities(binding.cleanupAuthorityRefs)
        cleanup_evidence["credentials"] = [
            item.model_dump(by_alias=True, mode="json")
            for item in await self._credentials.cleanup_all(credential_handles)
        ]
        settlement = await self._complete_canonical_cleanup(cleanup_claim)
        cleanup_evidence["canonicalCleanup"] = settlement
        evidence_ref: str | None = None
        if self._artifacts is not None:
            try:
                evidence_ref = await self._artifacts.write_json(
                    request=request,
                    name="generic-host-cleanup.json",
                    payload={
                        "bindingId": binding.bindingId,
                        "executionPlanRef": binding.executionPlanRef,
                        "results": cleanup_evidence,
                        "providerCapacityReleaseOrder": "last",
                    },
                    link_type="evidence.cleanup",
                )
            except Exception as exc:
                if artifact_storage_outage(exc) is None:
                    raise
                # The host is already stopped. Holding provider capacity until
                # the store recovers would block the step's successor too.
                logger.warning(
                    "Cleanup evidence for binding %s was not stored (%s); "
                    "settlement stays on the binding",
                    binding.bindingId,
                    getattr(exc, "code", type(exc).__name__),
                )
        # The host is gone and the lease is still held: read the usage this
        # run leaves behind, then release capacity after all credential state.
        await self._capture_account_usage(
            acquired, phase="before_release", binding=binding
        )
        await self._provider_leases.release_all(acquired)
        attestation_refs = dict(binding.attestationRefs)
        if evidence_ref:
            attestation_refs["cleanupAttestationRef"] = evidence_ref
        binding = await self._update_binding(
            binding,
            state=RuntimeBindingState.cleaned,
            updates={
                "attestationRefs": attestation_refs,
                "phaseResults": {
                    **(binding.phaseResults or {}),
                    "cleanupSettlement": settlement,
                },
            },
        )
        return binding, host_lease

    async def _capture_account_usage(
        self,
        acquired: tuple[Any, ...],
        *,
        phase: str,
        binding: StableRuntimeBinding,
    ) -> None:
        """Persist each held profile's provider-reported usage at a run boundary.

        Read each profile before credential preparation and after host removal,
        while the step still holds the lease. Each read is bounded and advisory
        so Settings can show usage without changing the step's result or cleanup.
        """

        capture = self._account_usage_capture
        if capture is None:
            return
        # Workflow-admitted profiles share one lease reference, so a profile's
        # use is its profile and lease together; extra slots read once.
        read: set[tuple[str, str]] = set()
        for item in acquired:
            use = (item.provider_profile_ref, item.provider_lease_ref)
            if use in read:
                continue
            read.add(use)
            try:
                async with asyncio.timeout(_ACCOUNT_USAGE_CAPTURE_SECONDS):
                    outcome = await capture(
                        profile_id=item.provider_profile_ref,
                        provider_lease_ref=item.provider_lease_ref,
                        credential_generation=item.credential_generation,
                        phase=phase,
                        runtime_binding_ref=binding.bindingId,
                    )
            except Exception as exc:
                logger.warning(
                    "Account usage %s read for profile %s did not complete (%s)",
                    phase,
                    item.provider_profile_ref,
                    type(exc).__name__,
                )
                continue
            logger.info(
                "Account usage %s read for profile %s: %s",
                phase,
                item.provider_profile_ref,
                (outcome or {}).get("status") if isinstance(outcome, dict) else None,
            )

    async def _drain_bound_session(
        self,
        binding: StableRuntimeBinding,
        host_lease: Any | None,
        host_context: dict[str, Any] | None,
    ) -> tuple[Any | None, dict[str, Any]]:
        if not binding.omnigentSessionId:
            return host_lease, {}
        try:
            return host_lease, {
                "session": await self._session_cleanup.drain(binding.omnigentSessionId)
            }
        except HarnessPlatformError as exc:
            if (
                exc.code != HarnessPlatformFailure.OMNIGENT_CLEANUP_DEFERRED
                or host_lease is None
                or (host_lease.status != "cleaned" and host_context is None)
            ):
                raise
            # The server cannot confirm a runner stop on an offline host.
            # This attempt's fenced Docker removal is stronger consumer-stop
            # evidence; an offline projection or failed stop alone is not.
            evidence: dict[str, Any] = {}
            if host_lease.status != "cleaned":
                host_lease = await self._host_leases.claim_cleanup(
                    host_lease.leaseRef, expected_generation=host_lease.generation
                )
                evidence["host"] = await self._host_runtime.cleanup(
                    host_context=host_context,
                    host_lease_ref=host_lease.leaseRef,
                    host_lease_generation=host_lease.launchGeneration,
                )
                host_lease = await self._host_leases.mark_cleaned(
                    host_lease.leaseRef, expected_generation=host_lease.generation
                )
            logger.warning(
                "Session drain failed; confirmed fenced removal of host lease %s",
                host_lease.leaseRef,
                exc_info=True,
            )
            evidence["session"] = {
                "drained": False,
                "sessionId": binding.omnigentSessionId,
                "reason": "host_removed_after_drain_failed",
                "errorCode": str(exc.code),
                "hostLeaseRef": host_lease.leaseRef,
                "hostLeaseGeneration": host_lease.launchGeneration,
            }
            return host_lease, evidence

    async def _publish_host_logs(
        self,
        request: AgentExecutionRequest,
        host_evidence: Any,
    ) -> Any:
        """Move the captured host log tail out of the evidence into an artifact.

        The cleanup evidence JSON is compact metadata; the log text itself is
        durable evidence and belongs in an artifact linked as ``hostLogsRef``.
        Publication failures are recorded, never raised: cleanup already
        removed the host and must not be reported as failed over evidence.
        """

        if not isinstance(host_evidence, dict) or "hostLogs" not in host_evidence:
            return host_evidence
        evidence = dict(host_evidence)
        logs = str(evidence.pop("hostLogs") or "")
        if not logs.strip():
            evidence["hostLogsRef"] = None
            evidence["hostLogsEmpty"] = True
            return evidence
        if self._artifacts is None:
            evidence["hostLogsRef"] = None
            evidence["hostLogsCaptureError"] = "no artifact gateway is configured"
            return evidence
        try:
            evidence["hostLogsRef"] = await self._artifacts.write_text(
                request=request,
                name="generic-host-logs.txt",
                payload=logs,
                link_type="evidence.host_logs",
            )
        except Exception as exc:  # noqa: BLE001 - evidence must not fail cleanup
            evidence["hostLogsRef"] = None
            evidence["hostLogsCaptureError"] = (
                f"artifact publication failed: {type(exc).__name__}"
            )
        return evidence

    async def _recovered_session_id(self, binding: StableRuntimeBinding) -> str:
        """Resolve the canonical session a recovery scan is about to clean up.

        Recovery has no admitted request, so it resolves the session through the
        provider session the turn boundary attached to it. Before attachment,
        in-band cleanup resolves persisted canonical admission authority.
        """

        if self._cleanup_authority is None or not binding.omnigentSessionId:
            return ""
        return await self._cleanup_authority.resolve_session_id(
            binding.omnigentSessionId
        )

    async def _claim_canonical_cleanup(
        self, session_id: str, *, report_completed: bool = False
    ) -> Any:
        """Return the shared cleanup claim, or the not-owned sentinel.

        With ``report_completed`` settled cleanup is returned as
        :class:`CanonicalCleanupCompleted` instead of reading as not owned.
        """

        if self._cleanup_authority is None or not session_id:
            return None
        if report_completed:
            claim = await self._cleanup_authority.claim_or_completed(
                session_id, owner_class=_GENERIC_HOST_CLEANUP_OWNER
            )
        else:
            claim = await self._cleanup_authority.claim(
                session_id, owner_class=_GENERIC_HOST_CLEANUP_OWNER
            )
        return claim if claim is not None else _CLEANUP_NOT_OWNED

    async def _complete_canonical_cleanup(self, claim: Any) -> dict[str, Any]:
        if claim is None:
            return {"status": "not_required"}
        if self._cleanup_authority is None:
            raise HarnessPlatformError(
                "persisted cleanup claim requires its canonical authority",
                code=HarnessPlatformFailure.OMNIGENT_GENERIC_REALIZER_NOT_READY,
            )
        if not await self._cleanup_authority.complete(claim):
            raise HarnessPlatformError(
                "canonical cleanup settlement was fenced by newer authority",
                code=HarnessPlatformFailure.OMNIGENT_RUNTIME_BINDING_CONFLICT,
            )
        return {
            "status": "completed",
            "sessionId": claim.session_id,
            "generation": claim.generation,
        }

    async def _update_binding(
        self,
        binding: StableRuntimeBinding,
        *,
        state: RuntimeBindingState | None = None,
        updates: dict[str, Any] | None = None,
    ) -> StableRuntimeBinding:
        return await self._runtime_bindings.update(
            binding.bindingId,
            expected_revision=binding.revision,
            expected_fencing_generation=binding.fencingGeneration,
            state=state,
            updates=updates,
        )

    def _capability_renewal_schedule(
        self,
        *,
        request: AgentExecutionRequest,
        plan: OmnigentExecutionPlanEnvelope,
        host_lease_ref: str,
        host_context: dict[str, Any],
        renew_first: bool,
    ) -> _CapabilityRenewalSchedule | None:
        """Renew capabilities at half their lifetime while the host is live.

        Capabilities are minted for the launch timeout, while the session runs
        until its activity deadline as long as it makes progress.
        """

        renewal = host_context.get("capabilityRenewal")
        if not isinstance(renewal, dict) or not host_context.get("controlVolumeRef"):
            return None

        async def renew() -> tuple[str, ...]:
            return await self._host_runtime.renew_runtime_capabilities(
                request=request,
                plan=plan,
                host_lease_ref=host_lease_ref,
                host_context=host_context,
            )

        interval = float(renewal["lifetimeSeconds"]) / 2
        return _CapabilityRenewalSchedule(
            renew=renew,
            interval_seconds=interval,
            due_at=time.monotonic() + (0.0 if renew_first else interval),
        )

    async def _renew_capabilities(
        self,
        schedule: _CapabilityRenewalSchedule,
    ) -> _CapabilityRenewalSchedule | None:
        try:
            renewed = await schedule.renew()
        except Exception as exc:
            # A failed renewal must not end the session; try again after one
            # heartbeat interval while the current capability remains valid.
            logger.warning(
                "generic host capability renewal failed; retrying in %ss: %s: %s",
                self._heartbeat_interval,
                type(exc).__name__,
                exc,
            )
            return replace(
                schedule, due_at=time.monotonic() + self._heartbeat_interval
            )
        if not renewed:
            return None
        return replace(schedule, due_at=time.monotonic() + schedule.interval_seconds)

    def _github_projection_renewal(
        self,
        *,
        request: AgentExecutionRequest,
        plan: OmnigentExecutionPlanEnvelope,
        sink: RuntimeBindingSessionAuthoritySink,
        settings: Any,
        expires_at: str | None,
        renew_first: bool,
    ) -> _GithubProjectionRenewal | None:
        """Re-issue the agent's gh projection before its issuance lapses.

        Each refresh reserves a newer projection under the session's binding
        lock and re-acquires the same frozen collaboration binding, so it
        never changes connection, installation, repositories or operations;
        the projection fence keeps an older writer from replacing it.
        """

        if not isinstance(settings, dict):
            return None
        due_at = (
            time.monotonic()
            if renew_first
            else _github_refresh_due(
                expires_at, minimum_seconds=self._heartbeat_interval
            )
        )
        if due_at is None:
            return None

        async def refresh() -> str | None:
            from moonmind.omnigent.runtime_bindings import validate_github_projection

            reservation = await sink.reserve_github_projection()

            async def verify() -> None:
                await validate_github_projection(
                    self._runtime_bindings, sink.binding.bindingId, reservation
                )

            return await self._host_runtime.refresh_github_projection(
                request=request,
                plan=plan,
                writer_image_ref=str(settings["writerImageRef"]),
                expected_omnigent_version=str(
                    settings.get("expectedOmnigentVersion") or ""
                ),
                runtime_uid=int(settings["runtimeUid"]),
                runtime_gid=int(settings["runtimeGid"]),
                repository_owner_ref=str(reservation["ownerRef"]),
                authority_sink=sink.record_authority,
                projection_reservation=reservation,
                projection_verifier=verify,
            )

        return _GithubProjectionRenewal(refresh=refresh, due_at=due_at)

    async def _refresh_github_projection(
        self, schedule: _GithubProjectionRenewal
    ) -> _GithubProjectionRenewal | None:
        try:
            expires_at = await schedule.refresh()
        except Exception as exc:
            # The published issuance stays in place while it is valid; a
            # failed or refused re-issue never writes another credential.
            logger.warning(
                "generic host GitHub projection refresh failed; retrying in %ss: "
                "%s: %s",
                self._heartbeat_interval,
                type(exc).__name__,
                exc,
            )
            return replace(
                schedule, due_at=time.monotonic() + self._heartbeat_interval
            )
        due_at = _github_refresh_due(
            expires_at, minimum_seconds=self._heartbeat_interval
        )
        return None if due_at is None else replace(schedule, due_at=due_at)

    async def _drive_session(
        self,
        *,
        request: AgentExecutionRequest,
        sink: RuntimeBindingSessionAuthoritySink,
        host_lease: Any,
        plan: OmnigentExecutionPlanEnvelope,
        capability_renewal: _CapabilityRenewalSchedule | None = None,
        github_renewal: _GithubProjectionRenewal | None = None,
    ) -> AgentRunResult:
        """Keep both durable ownership leases fresh while a turn is active."""

        workflow_id, _step_execution_id = _execution_identity(request)
        await self._notify_execution_state(
            workflow_id,
            "running",
            "Agent is running.",
        )
        stop = asyncio.Event()
        if request.workspace_spec.get("workspaceLocator") and "workspace" not in (sink.binding.phaseResults or {}):
            await sink.record_phase("workspace", request.model_dump(
                by_alias=True, mode="json", exclude_none=True,
                include={
                    "agent_kind", "agent_id", "correlation_id", "idempotency_key",
                    "step_execution", "omnigent_execution_plan",
                },
            ) | {"workspaceSpec": dict(request.workspace_spec)})

        async def heartbeat_loop() -> None:
            while True:
                try:
                    await asyncio.wait_for(
                        stop.wait(), timeout=self._heartbeat_interval
                    )
                    return
                except TimeoutError:
                    await sink.heartbeat()
                    await self._host_leases.heartbeat(
                        host_lease.leaseRef,
                        expected_generation=host_lease.generation,
                        ttl_seconds=self._heartbeat_ttl,
                    )

        async def renewal_loop(
            schedule: Any, renew: Callable[[Any], Awaitable[Any]]
        ) -> None:
            # Separate from the ownership heartbeats so a slow Docker command
            # during renewal can never let the leases lapse.
            while schedule is not None:
                try:
                    await asyncio.wait_for(
                        stop.wait(),
                        timeout=max(0.0, schedule.due_at - time.monotonic()),
                    )
                    return
                except TimeoutError:
                    schedule = await renew(schedule)

        async def deliver_continuation(ordinal, instruction, recorded_result):
            from moonmind.omnigent.control_plane.turn_sources import TurnSource
            from moonmind.schemas.agent_runtime_models import CanonicalTurnLineage

            if request.step_execution is None:
                raise HarnessPlatformError(
                    "Contract continuation requires the admitted Step Execution owner",
                    code=HarnessPlatformFailure.OMNIGENT_RUNTIME_BINDING_CONFLICT,
                )
            turn_request = request.model_copy(update={
                "idempotency_key": f"{request.idempotency_key}:terminal-contract:{ordinal}",
                "step_execution": request.step_execution.model_copy(update={
                    "canonical_turn_lineage": CanonicalTurnLineage(
                        source=TurnSource.TERMINAL_CONTRACT_CONTINUATION.value,
                        base_step_execution_id=request.step_execution.step_execution_id,
                    ),
                }),
            })

            async def deliver():
                result = await self._session_driver(
                    turn_request, session_authority_sink=sink,
                    resume_session_id=sink.binding.omnigentSessionId,
                    first_message_text=instruction, allow_same_session_continuation=True,
                )
                # Save before command settlement: a replacement worker can
                # reconcile the receipt without submitting another billed turn.
                await sink.record_phase(f"turn:{ordinal}", result.model_dump(
                    mode="json", by_alias=True, exclude_none=True,
                ))
                return result

            return await deliver_canonical_turn(
                self._turn_commands, request=turn_request, plan=plan,
                command_type="terminal_contract_continuation", operation=deliver,
                recorded_result=recorded_result,
                session_id=await self._recovered_session_id(sink.binding),
            )

        async def complete_attempt():
            result = await complete_skill_turns(
                request=request, sink=sink, driver=self._session_driver,
                inspect_terminal=self._inspect_terminal,
                deliver_continuation=deliver_continuation,
            )
            if "compute" not in (sink.binding.phaseResults or {}):
                await sink.record_phase("compute", result.model_dump(by_alias=True, mode="json", exclude_none=True))
            return await self._finish_execution(request, sink, result)

        renewal = capability_renewal
        if renewal is not None and time.monotonic() >= renewal.due_at:
            # A resumed agent may call `moonmind container` at once, so an
            # already-due renewal completes before the session is driven.
            renewal = await self._renew_capabilities(renewal)
        if github_renewal is not None and time.monotonic() >= github_renewal.due_at:
            # Likewise its first `gh` call needs a live issuance.
            github_renewal = await self._refresh_github_projection(github_renewal)
        driver_task = asyncio.create_task(complete_attempt())
        heartbeat_task = asyncio.create_task(heartbeat_loop())
        renewal_task = asyncio.create_task(
            renewal_loop(renewal, self._renew_capabilities)
        )
        github_renewal_task = asyncio.create_task(
            renewal_loop(github_renewal, self._refresh_github_projection)
        )
        try:
            done, _pending = await asyncio.wait(
                {driver_task, heartbeat_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if heartbeat_task in done and not driver_task.done():
                await cancel_and_wait(driver_task, repeat=False)
                await heartbeat_task
                raise HarnessPlatformError(
                    "generic host heartbeat stopped before session completion",
                    code=HarnessPlatformFailure.OMNIGENT_RUNTIME_BINDING_CONFLICT,
                )
            result = await driver_task
            stop.set()
            await heartbeat_task
            return result
        finally:
            stop.set()
            from moonmind.omnigent.activity_ownership import delivery_was_revoked

            # A revoked delivery only closes its transports, so a cancel the
            # HTTP stack absorbed is repeated. Any other cancel lets the
            # driver finish its owned stop, capture and delete.
            await cancel_and_wait(driver_task, repeat=delivery_was_revoked())
            await cancel_and_wait(heartbeat_task, renewal_task, github_renewal_task)

    async def _inspect_terminal(self, request):
        return await self._workspace_publisher.inspect_request_terminal(request)

    async def _assert_host_capacity_admits(self) -> None:
        """Refuse a new host allocation when the host count is full.

        The workflow checks host capacity before the Activity starts, so
        reaching a refusal here means the lease ledger changed in between.
        Failing closed with a typed, waitable code preserves the run's queued
        position instead of launching beyond the configured host count; it
        never waits, because a wait here would occupy the execution Activity.
        """

        if self._host_capacity_admission is None:
            return
        decision = await self._host_capacity_admission.evaluate()
        if decision.admitted:
            return
        raise HarnessPlatformError(
            decision.waiting_reason,
            code=HarnessPlatformFailure.OMNIGENT_HOST_CAPACITY_UNAVAILABLE,
        )

    async def _notify_execution_state(
        self,
        workflow_id: str,
        state: str,
        reason: str,
    ) -> None:
        """Best-effort projection of Activity-owned lifecycle state.

        MoonLadderStudios/MoonMind#1088: retained compatibility, not a
        second progress mechanism. All three Activity emission sites in
        this file funnel through this single notifier, which delegates to
        the injected ``execution_state_notifier`` (production wires
        ``notify_execution_state``). The sole consumer is the retained
        ``MoonMindUserWorkflow.child_state_changed`` handler
        (``moonmind/workflows/temporal/workflows/run.py``), kept for old
        histories and mixed-worker rollout; convergence with the typed
        ``agent_run_progress`` projection on new histories is proven by
        ``test_mixed_worker_legacy_then_progress_converges``. No new
        signal, store, or mutation API is introduced here.
        """

        if self._execution_state_notifier is None:
            return
        try:
            await self._execution_state_notifier(workflow_id, state, reason)
        except Exception:
            # Capacity, host, session, and cleanup authority remain primary.
            # A projection failure must not create or erase provider capacity.
            logger.warning(
                "Could not project generic Omnigent execution state %s for %s",
                state,
                workflow_id,
                exc_info=True,
            )

    def _bind_exact_host(
        self,
        request: AgentExecutionRequest,
        plan: OmnigentExecutionPlanEnvelope,
        host_context: dict[str, Any],
        binding: StableRuntimeBinding,
    ) -> AgentExecutionRequest:
        request = bind_omnigent_model_selection(
            request,
            model=plan.payload.modelConfig.qualifiedId,
            effort=plan.payload.modelConfig.effort,
            harness_id=plan.payload.harnessId,
            model_options=plan.payload.modelConfig.normalizedOptions,
        )
        host_id = str(host_context.get("omnigentHostId") or "").strip()
        if not host_id:
            raise HarnessPlatformError(
                "exact Omnigent host authority is missing",
                code=HarnessPlatformFailure.OMNIGENT_HOST_HARNESS_NOT_READY,
            )
        parameters = dict(request.parameters or {})
        omnigent = dict(parameters.get("omnigent") or {})
        source = plan.payload.agentSource
        agent_id = str(
            source.get("upstreamId") or source.get("importedAgentId") or ""
        ).strip()
        if not agent_id:
            raise HarnessPlatformError(
                "planned Agent source has no runnable upstream identity",
                code=HarnessPlatformFailure.OMNIGENT_AGENT_SOURCE_UNAVAILABLE,
            )
        omnigent["endpointRef"] = plan.payload.endpointRef
        omnigent["agent"] = {
            "agentId": agent_id,
            "harnessOverride": plan.payload.harnessId,
        }
        session = dict(omnigent.get("session") or {})
        session.update(
            {
                "hostType": "external",
                "hostId": host_id,
                "workspace": str(
                    host_context.get("workspacePath") or "/workspaces/run"
                ),
                "labels": {
                    **dict(session.get("labels") or {}),
                    "moonmind.runtime_binding_id": binding.bindingId,
                    "moonmind.execution_plan_ref": plan.planRef,
                },
            }
        )
        # Only this exact host's frozen credential projection owns process HOME.
        session.pop("processHome", None)
        if host_context.get("processHome"):
            session["processHome"] = host_context["processHome"]
        denied_tools = host_context.get("claudeDeniedTools") or []
        if denied_tools:
            from moonmind.provider_profiles.claude_configuration import (
                project_denied_tools,
            )

            session["terminalLaunchArgs"] = project_denied_tools(
                harness_id=plan.payload.harnessId,
                arguments=session.get("terminalLaunchArgs") or [],
                rules=denied_tools,
            )
        omnigent["session"] = session
        omnigent["capture"] = bind_retention_ceiling(
            plan.payload.capturePolicy,
            host_context.get("captureRetentionCeilingDays"),
        )
        primary_lease = binding.providerLeases.get("primary-model")
        if primary_lease is None and binding.providerLeases:
            primary_lease = binding.providerLeases[
                sorted(binding.providerLeases)[0]
            ]
        profile_authorization = {
            "hostClassRef": plan.payload.hostClassRef,
            "launchPolicyRef": plan.payload.launchPolicyRef,
            "executionRealizerRef": self.ref,
            "executionPlanRef": plan.planRef,
            "runtimeBindingRef": binding.bindingId,
            "runtimeBindingId": binding.bindingId,
            "hostBindingRef": binding.hostBindingRef,
            "hostLeaseRef": binding.hostLeaseRef,
            "endpointRef": plan.payload.endpointRef,
            "omnigentHostId": host_id,
            "materializedInputPaths": dict(
                host_context.get("materializedInputPaths") or {}
            ),
        }
        if primary_lease is not None:
            profile_authorization.update(
                {
                    "providerProfileId": primary_lease.get(
                        "providerProfileRef"
                    ),
                    "providerLeaseRef": primary_lease.get("providerLeaseRef"),
                    "credentialGeneration": primary_lease.get(
                        "credentialGeneration"
                    ),
                }
            )
        omnigent["_moonmindProfileAuthorization"] = profile_authorization
        parameters["omnigent"] = omnigent
        parameters["executionPlanRef"] = plan.planRef
        parameters["runtimeBindingRef"] = binding.bindingId
        return request.model_copy(update={"parameters": parameters})

    async def reconcile(self, plan_ref: str, runtime_binding_ref: str | None) -> None:
        """Recover an abandoned binding without repeating confirmed teardown.

        Canonical cleanup ownership is decided before any binding write, so a
        live competing claim or unverifiable completion is reported without
        advancing the fence. Cleanup this realizer already completed is settled
        from its exact evidence. Released resources are recorded in
        ``cleanupSettlement``, after which a pass only retries a deferred save.
        """

        if not runtime_binding_ref:
            return
        binding = await self._runtime_bindings.get(runtime_binding_ref)
        if binding is None or binding.executionPlanRef != plan_ref:
            raise HarnessPlatformError(
                "runtime binding is unavailable for reconciliation",
                code=HarnessPlatformFailure.OMNIGENT_RUNTIME_BINDING_CONFLICT,
            )
        if binding.state is RuntimeBindingState.cleaned:
            return
        saved_request = _recovery_request(binding)
        phases = binding.phaseResults or {}
        if "cleanupSettlement" in phases:
            await self._finish_recovery(binding, saved_request, retry_save=True)
            return
        recorded = phases.get("cleanupClaim") or {}
        session_id = await self._recovered_session_id(binding) or str(
            recorded.get("session_id") or ""
        )
        cleanup_claim = await self._claim_canonical_cleanup(
            session_id, report_completed=True
        )
        if cleanup_claim is _CLEANUP_NOT_OWNED:
            # Recovery must not release a host or credentials that a live
            # cleanup owner -- or a newly admitted turn -- now owns.
            raise HarnessPlatformError(
                "canonical cleanup authority is owned by another janitor",
                code=HarnessPlatformFailure.OMNIGENT_RUNTIME_BINDING_CONFLICT,
            )
        if isinstance(cleanup_claim, CanonicalCleanupCompleted):
            binding = await self._settle_completed_cleanup(binding, cleanup_claim)
            await self._finish_recovery(binding, saved_request, retry_save=True)
            return
        binding = await self._runtime_bindings.update(
            binding.bindingId,
            expected_revision=binding.revision,
            expected_fencing_generation=binding.fencingGeneration,
            state=RuntimeBindingState.cleanup_pending,
            increment_fence=True,
        )
        host_lease = (
            await self._host_leases.get(binding.hostLeaseRef)
            if binding.hostLeaseRef
            else None
        )
        cleanup_handles = await self._credentials.load_cleanup_handles(
            binding.providerLeases, binding.credentialRuntimeHandles
        )
        if host_lease is not None and host_lease.status != "cleaned":
            host_lease, _evidence = await self._drain_bound_session(
                binding, host_lease, host_lease.cleanupHandle
            )
        if saved_request is not None:
            # A failed drain may have already removed the owned host. Its
            # caller-owned workspace still needs saving after an interruption.
            binding = await self._save_or_retain(saved_request, binding)
        if host_lease is not None and host_lease.status != "cleaned":
            claimed = await self._host_leases.claim_cleanup(
                host_lease.leaseRef, expected_generation=host_lease.generation
            )
            if claimed.cleanupHandle:
                # Janitor recovery has no admitted request and therefore no
                # artifact scope; like the rest of this recovery path it
                # publishes no evidence artifacts, so the host log tail the
                # cleanup service returns has nowhere durable to go here.
                await self._host_runtime.cleanup(
                    host_context=claimed.cleanupHandle,
                    host_lease_ref=claimed.leaseRef,
                    host_lease_generation=claimed.launchGeneration,
                )
            await self._host_leases.mark_cleaned(
                claimed.leaseRef, expected_generation=claimed.generation
            )
        await self._host_runtime.cleanup_authorities(binding.cleanupAuthorityRefs)
        await self._credentials.cleanup_all(cleanup_handles)
        settlement = await self._complete_canonical_cleanup(cleanup_claim)
        await self._provider_leases.release_from_binding(binding.providerLeases)
        await self._finish_recovery(
            binding, saved_request, settlement=settlement, retry_save=False
        )

    async def _settle_completed_cleanup(
        self, binding: StableRuntimeBinding, completed: CanonicalCleanupCompleted
    ) -> StableRuntimeBinding:
        """Settle cleanup this realizer completed before the binding recorded it.

        This owner releases the host and credentials before it completes
        canonical cleanup, so completion by this owner's exact claim plus a
        released host lease proves only provider capacity can remain. Provider
        lease releases are fenced to their grant, so a repeat cannot free a
        newer holder. Anything less exact releases nothing.
        """

        recorded = (binding.phaseResults or {}).get("cleanupClaim")
        host_lease = (
            await self._host_leases.get(binding.hostLeaseRef)
            if binding.hostLeaseRef
            else None
        )
        expected = {
            "session_id": completed.session_id,
            "owner_class": _GENERIC_HOST_CLEANUP_OWNER,
            "claim_token": cleanup_claim_token(
                completed.session_id, _GENERIC_HOST_CLEANUP_OWNER
            ),
        }
        mismatches = [
            name
            for name, value in expected.items()
            if getattr(completed, name) != value
            or (recorded and recorded.get(name) != value)
        ]
        if host_lease is not None and host_lease.status != "cleaned":
            mismatches.append("hostLease")
        if mismatches:
            raise HarnessPlatformError(
                f"canonical cleanup of session {completed.session_id} completed at "
                f"generation {completed.generation} by {completed.owner_class}, "
                "but this binding has no exact evidence that its own resources "
                "were released (" + ", ".join(mismatches) + ")",
                code=HarnessPlatformFailure.OMNIGENT_CLEANUP_OWNERSHIP_UNVERIFIED,
            )
        await self._provider_leases.release_from_binding(binding.providerLeases)
        return await self._update_binding(
            binding,
            updates={
                "phaseResults": {
                    **(binding.phaseResults or {}),
                    "cleanupSettlement": {
                        "status": "already_completed",
                        "sessionId": completed.session_id,
                        "generation": completed.generation,
                    },
                },
            },
        )

    async def _finish_recovery(
        self,
        binding: StableRuntimeBinding,
        saved_request: AgentExecutionRequest | None,
        *,
        retry_save: bool,
        settlement: dict[str, Any] | None = None,
    ) -> None:
        """Mark released resources cleaned once any required save is durable.

        Until then the binding stays ``cleanup_pending`` so later passes retry
        only the save, and each pass reports the original failure and the
        retained copy. An elapsed retention window is never a save.
        """

        phases = binding.phaseResults or {}
        if retry_save and saved_request is not None and "saved" not in phases:
            binding = await self._save_or_retain(saved_request, binding)
            phases = binding.phaseResults or {}
        updates = None
        if settlement is not None and "cleanupSettlement" not in phases:
            updates = {"phaseResults": {**phases, "cleanupSettlement": settlement}}
        if saved_request is None or "saved" in phases:
            await self._runtime_bindings.update(
                binding.bindingId,
                expected_revision=binding.revision,
                expected_fencing_generation=binding.fencingGeneration,
                state=RuntimeBindingState.cleaned,
                updates=updates,
            )
            return
        if updates is not None:
            binding = await self._update_binding(binding, updates=updates)
        deferred = (binding.phaseResults or {}).get("saveDeferred") or {}
        try:
            location = str(
                self._workspace_publisher.resolve_request_workspace(
                    saved_request, must_exist=False
                )
            )
        except Exception:  # noqa: BLE001 - the locator still names the copy
            location = json.dumps(
                (saved_request.workspace_spec or {}).get("workspaceLocator"),
                sort_keys=True,
            )
        raise UnsavedWorkspaceRetained(
            cause=str(deferred.get("reasonCode") or "unknown"),
            recovery_location=location,
        )


def _recovery_request(binding: StableRuntimeBinding) -> AgentExecutionRequest | None:
    """Return the persisted request whose workspace recovery must save."""

    saved_request = (binding.phaseResults or {}).get("workspace")
    if not saved_request:
        return None
    # Historical receipts omitted the top-level copy of the Step Execution's
    # plan; recover only that proven omission.
    saved_request = dict(saved_request)
    step_plan = (saved_request.get("stepExecution") or {}).get(
        "omnigentExecutionPlan"
    )
    if step_plan and step_plan.get("planRef") != binding.executionPlanRef:
        raise HarnessPlatformError(
            "saved workspace plan differs from its runtime binding",
            code=HarnessPlatformFailure.OMNIGENT_RUNTIME_BINDING_CONFLICT,
        )
    if step_plan and "omnigentExecutionPlan" not in saved_request:
        saved_request["omnigentExecutionPlan"] = step_plan
    return AgentExecutionRequest.model_validate(saved_request)


class UnsavedWorkspaceRetained(HarnessPlatformError):
    """Runtime resources are released but the required save is still deferred.

    ``diagnostics`` carries the original save failure and where the only copy
    of the work is kept, for the operator.
    """

    def __init__(self, *, cause: str, recovery_location: str) -> None:
        super().__init__(
            f"workspace save is still deferred ({cause}); the only copy of the "
            f"work is retained at {recovery_location}",
            code=HarnessPlatformFailure.OMNIGENT_WORKSPACE_SAVE_DEFERRED,
        )
        self.diagnostics = {"cause": cause, "recoveryLocation": recovery_location}


__all__ = ["GenericOmnigentHostRealizer", "UnsavedWorkspaceRetained"]
