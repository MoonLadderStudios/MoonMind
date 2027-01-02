"""Durable container-job lifecycle for MoonLadderStudios/MoonMind#3277."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

from temporalio import workflow
from temporalio.common import RetryPolicy

with workflow.unsafe.imports_passed_through():
    from moonmind.schemas.container_job_models import (
        AuxiliaryOutcome,
        ContainerJobActivityRequest,
        ContainerJobActivityResult,
        ContainerJobBackendError,
        ContainerJobFailureClass,
        ContainerJobState,
        ContainerJobWorkflowInput,
        ContainerJobWorkflowResult,
        TerminalOutcome,
        failure_class_from_exception,
        failure_message_from_exception,
        terminal_gpu_observation,
    )
    from moonmind.workflows.temporal.activity_catalog import (
        build_default_activity_catalog,
    )

CATALOG = build_default_activity_catalog()
_TERMINAL = frozenset({"succeeded", "failed", "canceled", "timed_out"})
CONTAINER_JOB_TERMINAL_ROOT_CAUSE_MESSAGE_PATCH = (
    "container-job-terminal-root-cause-message-v1"
)
CONTAINER_JOB_CAPACITY_WAIT_PATCH = "container-job-shared-capacity-wait-v1"
CONTAINER_JOB_IMAGE_PULL_BUDGET_PATCH = "container-job-image-pull-budget-v1"
CONTAINER_JOB_LAUNCH_HEARTBEAT_PATCH = "container-job-launch-heartbeat-v1"
CONTAINER_JOB_BOUNDED_OBSERVE_HISTORY_PATCH = "container-job-bounded-observe-history-v1"
_LAUNCH_ACTIVITIES = frozenset(
    {"container_job.acquire_image", "container_job.create_container"}
)
_MAX_OBSERVE_INTERVAL_SECONDS = 300


def _observe_interval_seconds(configured: int, running_seconds: int) -> int:
    """Wait at most 1/60 of the time already running, within contract bounds.

    Noticing completion then costs under 2% of a job's runtime, while a job
    held for its 24-hour maximum polls about 500 times instead of 8,640 and
    stays far below Temporal's history limit, which would otherwise
    terminate it before stop, evidence publication, removal and cleanup.
    """

    return max(configured, min(_MAX_OBSERVE_INTERVAL_SECONDS, running_seconds // 60))


def _workflow_patch_enabled(patch_id: str) -> bool:
    try:
        return workflow.patched(patch_id)
    except Exception as exc:
        if exc.__class__.__name__ == "_NotInWorkflowEventLoopError":
            return True
        raise


@workflow.defn(name="MoonMind.ContainerJob")
class MoonMindContainerJobWorkflow:
    """Own one bounded job from acquisition through evidence and cleanup."""

    def __init__(self) -> None:
        self._state = ContainerJobState.QUEUED
        self._job_id: str | None = None
        self._cancel_requested = False
        self._projection_sequence = 0
        self._projection_repair_required = False

    @workflow.query(name="status")
    def status(self) -> dict[str, Any]:
        return {
            "jobId": self._job_id,
            "state": self._state,
            "cancellationRequested": self._cancel_requested,
            "projectionSequence": self._projection_sequence,
        }

    @workflow.signal(name="cancel")
    async def cancel(self) -> None:
        if self._state not in _TERMINAL:
            self._cancel_requested = True

    async def _activity(
        self, name: str, request: ContainerJobActivityRequest
    ) -> ContainerJobActivityResult:
        route = CATALOG.resolve_activity(name)
        start_to_close_seconds = route.timeouts.start_to_close_seconds
        schedule_to_close_seconds = route.timeouts.schedule_to_close_seconds
        max_attempts = route.retries.max_attempts
        heartbeat_timeout = (
            timedelta(seconds=route.timeouts.heartbeat_timeout_seconds)
            if route.timeouts.heartbeat_timeout_seconds is not None
            else None
        )
        if name in _LAUNCH_ACTIVITIES and not _workflow_patch_enabled(
            CONTAINER_JOB_LAUNCH_HEARTBEAT_PATCH
        ):
            # Histories recorded before launch heartbeats keep their commands:
            # no heartbeat, one create attempt, and the acquisition window
            # their earlier patches chose.
            (
                start_to_close_seconds,
                schedule_to_close_seconds,
                max_attempts,
            ) = self._recorded_launch_policy(name, request)
            heartbeat_timeout = None
        raw = await workflow.execute_activity(
            name,
            request.model_dump(mode="json", by_alias=True, exclude_none=True),
            task_queue=route.task_queue,
            start_to_close_timeout=timedelta(seconds=start_to_close_seconds),
            schedule_to_close_timeout=timedelta(seconds=schedule_to_close_seconds),
            heartbeat_timeout=heartbeat_timeout,
            retry_policy=RetryPolicy(
                maximum_attempts=max_attempts,
                maximum_interval=timedelta(seconds=route.retries.max_interval_seconds),
                non_retryable_error_types=list(route.retries.non_retryable_error_codes),
            ),
        )
        return ContainerJobActivityResult.model_validate(raw)

    @staticmethod
    def _recorded_launch_policy(
        name: str, request: ContainerJobActivityRequest
    ) -> tuple[int, int, int]:
        """Return the pre-heartbeat (start, schedule, attempts) for ``name``."""

        if name == "container_job.create_container":
            return 300, 300, 1
        if _workflow_patch_enabled(CONTAINER_JOB_IMAGE_PULL_BUDGET_PATCH):
            # Cold pulls/builds can take longer than the requested workload.
            return 1800, 2100, 3
        timeout_seconds = request.request.spec.timeout_seconds
        if request.request.spec.image_source_ref is not None:
            # Deployment-owned local recipes received a bounded build budget.
            return min(1800, timeout_seconds), min(2100, timeout_seconds + 300), 3
        # Direct-image histories retain the original five-minute command.
        return 300, 300, 3

    async def _project(
        self, request: ContainerJobActivityRequest, state: ContainerJobState
    ) -> bool:
        """Project ``state``; return whether the durable record accepted it."""

        self._state = state
        self._projection_sequence += 1
        request.state = state
        request.projection_sequence = self._projection_sequence
        try:
            await self._activity("container_job.project_status", request)
        except Exception:
            self._projection_repair_required = True
            return False
        return True

    async def _best_effort(
        self,
        name: str,
        request: ContainerJobActivityRequest,
    ) -> ContainerJobActivityResult | None:
        try:
            return await self._activity(name, request)
        except Exception:
            return None

    @workflow.run
    async def run(self, raw: dict[str, Any]) -> dict[str, Any]:
        inp = ContainerJobWorkflowInput.model_validate(raw)
        self._job_id = inp.job_id
        request = ContainerJobActivityRequest(
            jobId=inp.job_id,
            owner=inp.owner,
            ownershipToken=inp.ownership_token,
            request=inp.request,
            registryAuthorization=inp.registry_authorization,
            targetAuthorization=inp.target_authorization,
            workloadCredentials=inp.workload_credentials,
            waitForCapacity=_workflow_patch_enabled(CONTAINER_JOB_CAPACITY_WAIT_PATCH),
        )
        terminal_state = ContainerJobState.FAILED
        exit_code: int | None = None
        failure_class: ContainerJobFailureClass | None = ContainerJobFailureClass.INFRASTRUCTURE
        message: str | None = None

        async def execute_lifecycle() -> None:
            nonlocal terminal_state, exit_code, failure_class
            if not self._cancel_requested:
                await self._project(request, ContainerJobState.RESOLVING_WORKSPACE)
                resolved = await self._activity(
                    "container_job.resolve_workspace", request
                )
                request.resolved_workspace_ref = resolved.resolved_workspace_ref
                request.resolved_workspace_volume_name = (
                    resolved.resolved_workspace_volume_name
                )
                request.resolved_workspace_volume_subpath = (
                    resolved.resolved_workspace_volume_subpath
                )
                request.workspace_probe = resolved.workspace_probe
            if not self._cancel_requested:
                await self._project(request, ContainerJobState.ACQUIRING_IMAGE)
                image = await self._activity("container_job.acquire_image", request)
                image_waited = False
                while request.wait_for_capacity and image.capacity_wait and not self._cancel_requested:
                    image_waited = True
                    request.message = image.capacity_wait
                    await self._project(request, ContainerJobState.WAITING_FOR_CAPACITY)
                    try:
                        await workflow.wait_condition(
                            lambda: self._cancel_requested,
                            timeout=timedelta(seconds=30),
                        )
                    except TimeoutError:
                        # The bounded poll elapsed; recheck capacity before the next acquisition.
                        pass
                    if not self._cancel_requested:
                        await self._project(request, ContainerJobState.ACQUIRING_IMAGE)
                        image = await self._activity("container_job.acquire_image", request)
                if image_waited and image.capacity_wait is None:
                    request.message = None
                request.resolved_image_ref = image.resolved_image_ref
                request.image_observation = image.image_observation
            if not self._cancel_requested:
                reconciled = await self._activity(
                    "container_job.reconcile_container", request
                )
                request.container_ref = reconciled.container_ref
                if reconciled.cache_denial:
                    raise ContainerJobBackendError(ContainerJobFailureClass.CACHE_UNAVAILABLE, reconciled.cache_denial)
                if reconciled.assessment_authority_denial:
                    raise ContainerJobBackendError(
                        ContainerJobFailureClass.ASSESSMENT_AUTHORITY_DENIED,
                        reconciled.assessment_authority_denial,
                    )
                # A reattached container reports its own resolved GPU evidence;
                # create/start below supersede it for a fresh launch.
                request.gpu_observation = reconciled.gpu_observation
                if request.container_ref is None:
                    created = await self._activity(
                        "container_job.create_container", request
                    )
                    request.container_ref = created.container_ref
                    request.egress_attestation_ref = created.diagnostics_ref
                    request.resolved_cache_refs = created.resolved_cache_refs
                    request.cache_observations = created.cache_observations
                    request.gpu_observation = created.gpu_observation
                    request.resolved_resources = created.resolved_resources
                else:
                    # A reconciled container skips create; recover its republished
                    # launch attestation ref so terminal evidence still correlates
                    # the running workload with its enforced egress policy.
                    request.egress_attestation_ref = reconciled.diagnostics_ref
                    request.cache_observations = reconciled.cache_observations
                if not reconciled.running:
                    await self._project(request, ContainerJobState.STARTING)
                    started = await self._activity(
                        "container_job.start_container", request
                    )
                    while (
                        request.wait_for_capacity
                        and started.capacity_wait
                        and not self._cancel_requested
                    ):
                        request.message = started.capacity_wait
                        await self._project(
                            request, ContainerJobState.WAITING_FOR_CAPACITY
                        )
                        try:
                            await workflow.wait_condition(
                                lambda: self._cancel_requested,
                                timeout=timedelta(seconds=30),
                            )
                        except TimeoutError:
                            # The polling interval elapsed; retry admission
                            # under the existing overall job timeout.
                            pass
                        if not self._cancel_requested:
                            await self._project(request, ContainerJobState.STARTING)
                            started = await self._activity(
                                "container_job.start_container", request
                            )
                    if not started.capacity_wait:
                        request.message = None
                        request.resolved_resources = started.resolved_resources
                    if started.gpu_observation is not None:
                        # Launch evidence supersedes the pre-create support
                        # report for the same requested resource.
                        request.gpu_observation = started.gpu_observation
                    if started.diagnostics_ref:
                        # The complete row is published only after the actual
                        # workload is running and its endpoint, immutable image,
                        # architecture, and denials can be observed.
                        request.egress_attestation_ref = started.diagnostics_ref
            # Running state is projected once (again only if the write was
            # lost): the projection persists nothing an unchanged observation
            # alters. The live-log cursor and egress denials travel with the
            # observe request instead.
            bounded_history = _workflow_patch_enabled(
                CONTAINER_JOB_BOUNDED_OBSERVE_HISTORY_PATCH
            )
            running_projected = False
            running_seconds = 0
            while not self._cancel_requested and request.container_ref:
                if not (bounded_history and running_projected):
                    running_projected = await self._project(
                        request, ContainerJobState.RUNNING
                    )
                observed = await self._activity(
                    "container_job.observe_container", request
                )
                # Carry the resumable live-log cursor across polls so each poll
                # publishes only the newer log delta.
                request.log_cursor = observed.log_cursor
                if observed.egress_denial_observation is not None:
                    request.egress_denial_observation = (
                        observed.egress_denial_observation
                    )
                if observed.terminal_state is not None:
                    terminal_state = observed.terminal_state
                    exit_code = observed.exit_code
                    request.started_at = observed.started_at
                    request.finished_at = observed.finished_at
                    request.duration_ms = observed.duration_ms
                    failure_class = (
                        None
                        if terminal_state == ContainerJobState.SUCCEEDED
                        else ContainerJobFailureClass.EXECUTION
                    )
                    break
                interval_seconds = (
                    _observe_interval_seconds(
                        inp.observe_interval_seconds, running_seconds
                    )
                    if bounded_history
                    else inp.observe_interval_seconds
                )
                try:
                    await workflow.wait_condition(
                        lambda: self._cancel_requested,
                        timeout=timedelta(seconds=interval_seconds),
                    )
                except TimeoutError:
                    # The interval elapsed normally; continue polling the container.
                    pass
                running_seconds += interval_seconds
            if self._cancel_requested:
                terminal_state = ContainerJobState.CANCELED
                failure_class = ContainerJobFailureClass.CANCELED
        try:
            await asyncio.wait_for(
                execute_lifecycle(), timeout=inp.request.spec.timeout_seconds
            )
        except TimeoutError:
            terminal_state = ContainerJobState.TIMED_OUT
            if self._state == ContainerJobState.WAITING_FOR_CAPACITY:
                failure_class = ContainerJobFailureClass.RESOURCE_LIMIT_EXCEEDED
                message = f"container job exhausted its capacity wait budget; tests did not start: {request.message}"[
                    :2048
                ]
            else:
                failure_class = ContainerJobFailureClass.TIMEOUT
                message = "container job exceeded its timeout"
        except Exception as exc:
            terminal_state = ContainerJobState.FAILED
            # Preserve the trusted backend's specific failure class (denied image
            # use, unresolved credential, repository-scope mismatch, registry
            # auth failure) across the activity boundary; fall back to
            # infrastructure only when no class is carried.
            failure_class = (
                failure_class_from_exception(exc)
                or ContainerJobFailureClass.INFRASTRUCTURE
            )
            message = (
                (
                    failure_message_from_exception(exc)
                    if _workflow_patch_enabled(
                        CONTAINER_JOB_TERMINAL_ROOT_CAUSE_MESSAGE_PATCH
                    )
                    else str(exc)
                )
                or str(exc)
            )[:2048]

        request.terminal_state = terminal_state
        # Exit metadata is set before publication so the runtime-diagnostics
        # artifact records the authoritative exit/failure/timing evidence.
        request.exit_code = exit_code
        request.failure_class = failure_class
        request.message = message
        # A requested GPU resource is always observable, including when the job
        # was refused before the backend reported anything. CPU-only jobs stay
        # unchanged: the observation is absent.
        request.gpu_observation = terminal_gpu_observation(
            gpu=inp.request.spec.resources.gpu,
            observed=request.gpu_observation,
            failure_class=failure_class,
        )

        # Distinguish a workspace-visibility failure as its own status before the
        # terminal FAILED projection so a reader can tell it apart from a launch
        # or execution failure.
        if (
            terminal_state == ContainerJobState.FAILED
            and failure_class == ContainerJobFailureClass.WORKSPACE
        ):
            await self._project(request, ContainerJobState.WORKSPACE_NOT_VISIBLE)

        preserve_unstopped_denial = False
        if request.container_ref and (
            terminal_state in {ContainerJobState.CANCELED, ContainerJobState.TIMED_OUT}
            or failure_class in {ContainerJobFailureClass.ASSESSMENT_AUTHORITY_DENIED, ContainerJobFailureClass.CACHE_UNAVAILABLE}
        ):
            await self._project(request, ContainerJobState.CANCELING)
            stopped = await self._best_effort("container_job.stop_container", request)
            preserve_unstopped_denial = (
                stopped is None
                and failure_class in {ContainerJobFailureClass.ASSESSMENT_AUTHORITY_DENIED, ContainerJobFailureClass.CACHE_UNAVAILABLE}
            )
            if preserve_unstopped_denial:
                message = (
                    f"{message or 'Workload authority ended'}. Workload shutdown "
                    "is unconfirmed; owned work is retained for recovery."
                )[:2048]
                request.message = message

        logs_ref: str | None = None
        artifacts_ref: str | None = None
        events_ref: str | None = None
        await self._project(request, ContainerJobState.PUBLISHING_ARTIFACTS)
        request.publication_token = f"{inp.ownership_token}:publication"
        published = await self._best_effort("container_job.publish_evidence", request)
        if published is None:
            publication = AuxiliaryOutcome(state="failed")
        else:
            publication = AuxiliaryOutcome(
                state="succeeded", diagnosticsRef=published.diagnostics_ref
            )
            logs_ref = published.logs_ref
            artifacts_ref = published.artifacts_ref
            events_ref = published.events_ref

        # Cleanup publishes the observed post-removal restricted-egress record.
        # Thread the runtime diagnostics ref into that Activity so the two
        # immutable artifacts remain correlated without embedding either body
        # in workflow history.
        request.publication = publication

        await self._project(request, ContainerJobState.CLEANING_UP)
        # If authority ended but shutdown is uncertain, retain the owned
        # workload and its input/output storage for recovery. Never erase the
        # only recoverable copy while claiming a successful cancellation.
        removed = cleaned = None
        if not preserve_unstopped_denial:
            removed = await self._best_effort("container_job.remove_container", request)
            cleaned = await self._best_effort("container_job.cleanup", request)
        cleanup = AuxiliaryOutcome(
            state=(
                "succeeded"
                if (
                    removed is not None
                    and cleaned is not None
                    and cleaned.cleanup_succeeded is not False
                )
                else "failed"
            ),
            diagnosticsRef=cleaned.diagnostics_ref if cleaned is not None else None,
        )

        self._state = terminal_state
        request.cleanup_outcome = cleanup
        request.logs_ref = logs_ref
        request.artifacts_ref = artifacts_ref
        request.events_ref = events_ref
        await self._project(request, terminal_state)
        if self._projection_repair_required:
            repaired = await self._best_effort(
                "container_job.repair_projection", request
            )
            self._projection_repair_required = repaired is None

        result = ContainerJobWorkflowResult(
            jobId=inp.job_id,
            state=terminal_state,
            terminal=TerminalOutcome(
                exitCode=exit_code,
                failureClass=failure_class,
                message=message,
            ),
            publication=publication,
            cleanup=cleanup,
            logsRef=logs_ref,
            artifactsRef=artifacts_ref,
            projectionSequence=self._projection_sequence,
            projectionRepairRequired=self._projection_repair_required,
        )
        return result.model_dump(mode="json", by_alias=True, exclude_none=True)
