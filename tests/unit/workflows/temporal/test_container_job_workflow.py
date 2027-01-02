"""Focused lifecycle coverage for MoonLadderStudios/MoonMind#3277."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from temporalio.common import WorkflowIDReusePolicy
from temporalio.exceptions import ActivityError, ApplicationError

from moonmind.config.settings import settings
from moonmind.schemas.container_job_models import (
    ContainerJobActivityRequest,
    ContainerJobActivityResult,
    ContainerJobBackendError,
    ContainerJobFailureClass,
    ContainerJobWorkflowInput,
    ImageObservation,
    container_job_workflow_id,
    failure_class_from_exception,
)
from moonmind.workflows.temporal.activity_catalog import build_default_activity_catalog
from moonmind.workflows.temporal.activity_runtime import TemporalAgentRuntimeActivities
from moonmind.workflows.temporal.client import (
    TemporalClientAdapter,
    WorkflowStartResult,
)
from moonmind.workflows.temporal.container_job_backend import DockerContainerJobBackend
from moonmind.workflows.temporal.workflow_registry import workflow_fleet_workflow_types
from moonmind.workflows.temporal.workflows.container_job import (
    MoonMindContainerJobWorkflow,
)

JOB_ID = "container-job:0123456789abcdef0123456789abcdef"


def _wrapped_activity_error(cause: BaseException) -> ActivityError:
    error = ActivityError(
        "Activity task failed",
        scheduled_event_id=1,
        started_event_id=2,
        identity="container-job-worker",
        activity_type="container_job.acquire_image",
        activity_id="3",
        retry_state=None,
    )
    error.__cause__ = cause
    return error


def _input(*, timeout: int = 60) -> ContainerJobWorkflowInput:
    return ContainerJobWorkflowInput.model_validate(
        {
            "jobId": JOB_ID,
            "observeIntervalSeconds": 1,
            "request": {
                "idempotencyKey": "issue-3277",
                "source": {"source": "workflow", "workflowId": "mm:3277"},
                "spec": {
                    "image": "python:3.13",
                    "workspaceRef": {
                        "kind": "external_state",
                        "artifactRef": "art_workspace",
                    },
                    "command": ["python", "-V"],
                    "resources": {"cpuMillis": 1000, "memoryMiB": 512},
                    "timeoutSeconds": timeout,
                },
            },
        }
    )


def _source_input(*, timeout: int = 3600) -> ContainerJobWorkflowInput:
    raw = _input(timeout=timeout).model_dump(
        mode="json", by_alias=True, exclude_none=True
    )
    spec = raw["request"]["spec"]
    spec.pop("image")
    spec["imageSourceRef"] = "moonmind-python-tests"
    return ContainerJobWorkflowInput.model_validate(raw)


def test_workflow_identity_registration_and_activity_routes() -> None:
    assert container_job_workflow_id(JOB_ID) == f"container-job-workflow:{JOB_ID}"
    assert "MoonMind.ContainerJob" in workflow_fleet_workflow_types(settings.temporal)
    routes = [
        item
        for item in build_default_activity_catalog().activities
        if item.family == "container_job"
    ]
    assert len(routes) == 16
    assert {route.activity_type for route in routes} >= {
        "container_job.assessment_readiness",
        "container_job.submit",
        "container_job.status",
        "container_job.cancel",
    }
    for name in ("container_job.acquire_image", "container_job.create_container"):
        route = build_default_activity_catalog().resolve_activity(name)
        # A hard-killed worker is noticed within a minute, and the activity
        # keeps budget for a retry after a late loss.
        assert route.timeouts.heartbeat_timeout_seconds == 60
        assert route.heartbeat_required is True
        assert route.retries.max_attempts == 3
        assert (
            route.timeouts.schedule_to_close_seconds
            >= 2 * route.timeouts.start_to_close_seconds
        )


def _activity_request(inp: ContainerJobWorkflowInput) -> ContainerJobActivityRequest:
    return ContainerJobActivityRequest(
        jobId=inp.job_id,
        ownershipToken=inp.ownership_token,
        request=inp.request,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("enabled_patches", "activity", "expected"),
    [
        # New executions: heartbeat, and room for one full retry.
        (
            "all",
            "container_job.acquire_image",
            (1800, 3660, 3, timedelta(seconds=60)),
        ),
        (
            "all",
            "container_job.create_container",
            (300, 660, 3, timedelta(seconds=60)),
        ),
        # Histories recorded before launch heartbeats keep their commands.
        (
            {"container-job-image-pull-budget-v1"},
            "container_job.acquire_image",
            (1800, 2100, 3, None),
        ),
        (
            {"container-job-image-pull-budget-v1"},
            "container_job.create_container",
            (300, 300, 1, None),
        ),
        (set(), "container_job.acquire_image", (300, 300, 3, None)),
    ],
)
async def test_launch_activities_heartbeat_with_retry_budget_for_new_histories(
    monkeypatch, enabled_patches, activity, expected
) -> None:
    from moonmind.workflows.temporal.workflows import container_job as module

    monkeypatch.setattr(
        module,
        "_workflow_patch_enabled",
        lambda patch: enabled_patches == "all" or patch in enabled_patches,
    )
    execute_activity = AsyncMock(return_value={})
    monkeypatch.setattr(module.workflow, "execute_activity", execute_activity)

    await MoonMindContainerJobWorkflow()._activity(
        activity, _activity_request(_input(timeout=3600))
    )

    options = execute_activity.await_args.kwargs
    assert (
        options["start_to_close_timeout"],
        options["schedule_to_close_timeout"],
        options["retry_policy"].maximum_attempts,
        options["heartbeat_timeout"],
    ) == (
        timedelta(seconds=expected[0]),
        timedelta(seconds=expected[1]),
        expected[2],
        expected[3],
    )


@pytest.mark.asyncio
async def test_container_job_call_heartbeats_while_backend_is_pending() -> None:
    import asyncio
    import dataclasses
    from types import SimpleNamespace

    from temporalio.testing import ActivityEnvironment

    release = asyncio.Event()

    async def acquire_image(request):
        # A cold pull or build: the backend call outlives several heartbeats.
        await release.wait()
        return {"resolvedImageRef": "sha256:image"}

    heartbeats: list[tuple] = []

    def on_heartbeat(*details) -> None:
        heartbeats.append(details)
        if len(heartbeats) == 2:
            release.set()

    activities = TemporalAgentRuntimeActivities(
        container_job_backend=SimpleNamespace(acquire_image=acquire_image)
    )
    env = ActivityEnvironment()
    env.info = dataclasses.replace(env.info, heartbeat_timeout=timedelta(seconds=0.3))
    env.on_heartbeat = on_heartbeat
    inp = _input()
    result = await asyncio.wait_for(
        env.run(
            activities.container_job_acquire_image,
            {
                "jobId": JOB_ID,
                "ownershipToken": inp.ownership_token,
                "request": inp.request.model_dump(mode="json", by_alias=True),
            },
        ),
        timeout=10,
    )

    assert result["resolvedImageRef"] == "sha256:image"
    assert heartbeats == [({"operation": "acquire_image"},)] * 2


@pytest.mark.asyncio
async def test_start_container_job_is_asynchronous_start_or_attach() -> None:
    adapter = TemporalClientAdapter()
    adapter.start_workflow = AsyncMock(
        return_value=WorkflowStartResult(
            workflow_id=container_job_workflow_id(JOB_ID), run_id="run-1"
        )
    )
    result = await adapter.start_container_job(_input())
    assert result.workflow_id == container_job_workflow_id(JOB_ID)
    assert (
        adapter.start_workflow.await_args.kwargs["workflow_type"]
        == "MoonMind.ContainerJob"
    )
    assert (
        adapter.start_workflow.await_args.kwargs["id_reuse_policy"]
        == WorkflowIDReusePolicy.REJECT_DUPLICATE
    )


@pytest.mark.asyncio
async def test_local_source_gets_build_budget_without_changing_direct_image_history(
    monkeypatch,
) -> None:
    calls: list[dict] = []
    monkeypatch.setattr(
        "moonmind.workflows.temporal.workflows.container_job.workflow.patched",
        lambda _patch: False,
    )

    async def execute_activity(_name, _payload, **kwargs):
        calls.append(kwargs)
        return {}

    monkeypatch.setattr(
        "moonmind.workflows.temporal.workflows.container_job.workflow.execute_activity",
        execute_activity,
    )
    workflow_instance = MoonMindContainerJobWorkflow()
    for inp in (_input(timeout=3600), _source_input(timeout=3600)):
        request = ContainerJobActivityRequest(
            jobId=inp.job_id,
            ownershipToken=inp.ownership_token,
            request=inp.request,
        )
        await workflow_instance._activity("container_job.acquire_image", request)

    assert calls[0]["start_to_close_timeout"] == timedelta(seconds=300)
    assert calls[0]["schedule_to_close_timeout"] == timedelta(seconds=300)
    assert calls[1]["start_to_close_timeout"] == timedelta(seconds=1800)
    assert calls[1]["schedule_to_close_timeout"] == timedelta(seconds=2100)


@pytest.mark.asyncio
async def test_cold_direct_image_pull_has_acquisition_budget_independent_of_workload(
    monkeypatch,
) -> None:
    execute_activity = AsyncMock(return_value={})
    monkeypatch.setattr(
        "moonmind.workflows.temporal.workflows.container_job.workflow.execute_activity",
        execute_activity,
    )
    monkeypatch.setattr(
        "moonmind.workflows.temporal.workflows.container_job.workflow.patched",
        lambda _patch: True,
    )
    inp = _input(timeout=900)
    request = ContainerJobActivityRequest(
        jobId=inp.job_id,
        ownershipToken=inp.ownership_token,
        request=inp.request,
    )
    await MoonMindContainerJobWorkflow()._activity(
        "container_job.acquire_image", request
    )
    options = execute_activity.await_args.kwargs
    assert options["start_to_close_timeout"] == timedelta(seconds=1800)
    assert options["schedule_to_close_timeout"] == timedelta(seconds=3660)
    assert request.request.spec.timeout_seconds == 900


@pytest.mark.asyncio
async def test_typed_activity_boundary_delegates_to_backend() -> None:
    backend = type(
        "Backend",
        (),
        {"resolve_workspace": AsyncMock(return_value={"resolvedWorkspaceRef": "ws:1"})},
    )()
    activities = TemporalAgentRuntimeActivities(container_job_backend=backend)
    inp = _input()
    result = await activities.container_job_resolve_workspace(
        {
            "jobId": JOB_ID,
            "ownershipToken": inp.ownership_token,
            "request": inp.request.model_dump(mode="json", by_alias=True),
        }
    )
    assert result["resolvedWorkspaceRef"] == "ws:1"
    backend.resolve_workspace.assert_awaited_once()


@pytest.mark.asyncio
async def test_backend_denial_becomes_nonretryable_application_error() -> None:
    async def deny(request):
        raise ContainerJobBackendError(
            ContainerJobFailureClass.IMAGE_USE_DENIED, "not authorized"
        )

    backend = type("Backend", (), {"acquire_image": staticmethod(deny)})()
    activities = TemporalAgentRuntimeActivities(container_job_backend=backend)
    inp = _input()
    payload = {
        "jobId": JOB_ID,
        "ownershipToken": inp.ownership_token,
        "request": inp.request.model_dump(mode="json", by_alias=True),
    }
    with pytest.raises(ApplicationError) as excinfo:
        await activities.container_job_acquire_image(payload)
    assert excinfo.value.non_retryable
    assert excinfo.value.type == "image_use_denied"
    assert (
        failure_class_from_exception(excinfo.value)
        == ContainerJobFailureClass.IMAGE_USE_DENIED
    )


@pytest.mark.asyncio
async def test_fail_closed_launch_is_not_retried_across_activity_boundary() -> None:
    async def remove_and_fail(request):
        raise ContainerJobBackendError(
            ContainerJobFailureClass.LAUNCH,
            "restricted-egress running launch evidence could not be persisted",
        )

    backend = type("Backend", (), {"start_container": staticmethod(remove_and_fail)})()
    activities = TemporalAgentRuntimeActivities(container_job_backend=backend)
    inp = _input()
    payload = {
        "jobId": JOB_ID,
        "ownershipToken": inp.ownership_token,
        "request": inp.request.model_dump(mode="json", by_alias=True),
    }

    with pytest.raises(ApplicationError) as excinfo:
        await activities.container_job_start_container(payload)

    assert excinfo.value.non_retryable
    assert excinfo.value.type == "launch"


@pytest.mark.asyncio
async def test_resource_capacity_failure_crosses_activity_boundary() -> None:
    async def deny(request):
        raise ContainerJobBackendError(
            ContainerJobFailureClass.RESOURCE_LIMIT_EXCEEDED,
            "retry after another container job finishes",
        )

    backend = type("Backend", (), {"start_container": staticmethod(deny)})()
    activities = TemporalAgentRuntimeActivities(container_job_backend=backend)
    inp = _input()
    payload = {
        "jobId": JOB_ID,
        "ownershipToken": inp.ownership_token,
        "request": inp.request.model_dump(mode="json", by_alias=True),
    }

    with pytest.raises(ApplicationError) as excinfo:
        await activities.container_job_start_container(payload)

    assert not excinfo.value.non_retryable
    assert excinfo.value.type == "resource_limit_exceeded"
    assert (
        failure_class_from_exception(excinfo.value)
        == ContainerJobFailureClass.RESOURCE_LIMIT_EXCEEDED
    )


@pytest.mark.asyncio
async def test_production_backend_makes_every_registered_activity_callable(
    tmp_path,
) -> None:
    workspace = tmp_path / "art_workspace"
    workspace.mkdir()
    commands: list[tuple[str, ...]] = []

    async def runner(args):
        args = tuple(args)
        commands.append(args)
        if args[:2] == ("image", "inspect"):
            return 0, b"sha256:" + b"a" * 64, b""
        if args[0] == "info":
            # MoonLadderStudios/MoonMind#3881: the shared machine budget is
            # probed from memory *and* CPU count.
            return 0, f"{10 * 1024**3}\t16".encode(), b""
        if args[0] == "ps":
            return 0, b"", b""
        if args[:2] == ("inspect", "--format"):
            if args[2] == "{{json .Config.Labels}}":
                # Generic inspect probes plugins after a missing container;
                # the deployment proxy denies that unrelated object family.
                if (
                    "--type" not in args
                    or args[args.index("--type") + 1] != "container"
                ):
                    return 1, b"", b"Error response from daemon: 403 Forbidden"
                return 1, b"", b"Error: No such object: moonmind-container-job"
            if args[2] == "{{json .State}}":
                return 0, b'{"Running":false,"ExitCode":0}', b""
            return 1, b"", b"missing"
        if args[0] == "logs":
            return 0, b"completed", b""
        return 0, b"", b""

    publish = AsyncMock(return_value="art:logs")
    project = AsyncMock()
    backend = DockerContainerJobBackend(
        workspace_root=tmp_path,
        command_runner=runner,
        evidence_publisher=publish,
        projection_writer=project,
    )
    activities = TemporalAgentRuntimeActivities(container_job_backend=backend)
    inp = _input()
    payload = {
        "jobId": JOB_ID,
        "ownershipToken": inp.ownership_token,
        "request": inp.request.model_dump(mode="json", by_alias=True),
    }
    resolved = await activities.container_job_resolve_workspace(payload)
    payload["resolvedWorkspaceRef"] = resolved["resolvedWorkspaceRef"]
    image = await activities.container_job_acquire_image(payload)
    payload["resolvedImageRef"] = image["resolvedImageRef"]
    reconciliation = await activities.container_job_reconcile_container(payload)
    assert "containerRef" not in reconciliation
    assert reconciliation["running"] is False
    created = await activities.container_job_create_container(payload)
    payload["containerRef"] = created["containerRef"]
    await activities.container_job_start_container(payload)
    observed = await activities.container_job_observe_container(payload)
    assert observed["terminalState"] == "succeeded"
    await activities.container_job_stop_container(payload)
    evidence = await activities.container_job_publish_evidence(payload)
    assert evidence["logsRef"] == "art:logs"
    payload.update(
        {"state": "succeeded", "terminalState": "succeeded", "projectionSequence": 7}
    )
    await activities.container_job_project_status(payload)
    await activities.container_job_repair_projection(payload)
    await activities.container_job_remove_container(payload)
    await activities.container_job_cleanup(payload)
    assert any(command[0] == "create" for command in commands)
    create = next(command for command in commands if command[0] == "create")
    assert "sha256:" + "a" * 64 in create
    assert "python:3.13" not in create
    assert all("DOCKER_HOST" not in " ".join(command) for command in commands)
    assert project.await_count == 2


@pytest.mark.asyncio
async def test_backend_resolves_sandbox_relative_path(tmp_path) -> None:
    workspace = tmp_path / "temporal_sandbox" / "run-1" / "repo" / "nested"
    workspace.mkdir(parents=True)
    raw = _input().model_dump(mode="json", by_alias=True)
    raw["request"]["spec"]["workspaceRef"] = {
        "kind": "sandbox", "workspaceId": "run-1", "relativePath": "repo/nested"
    }
    inp = ContainerJobWorkflowInput.model_validate(raw)
    backend = DockerContainerJobBackend(workspace_root=tmp_path)
    result = await backend.resolve_workspace(
        ContainerJobActivityRequest(
            jobId=JOB_ID,
            ownershipToken=inp.ownership_token,
            request=inp.request,
        )
    )
    assert result.resolved_workspace_ref == str(workspace.resolve())


def _result_for(name: str) -> ContainerJobActivityResult:
    if name.endswith("resolve_workspace"):
        return ContainerJobActivityResult(
            resolvedWorkspaceRef="ws:resolved",
            resolvedWorkspaceVolumeName="agent_workspaces",
            resolvedWorkspaceVolumeSubpath="run-1/repo",
        )
    if name.endswith("acquire_image"):
        return ContainerJobActivityResult(resolvedImageRef="sha256:image")
    if name.endswith("reconcile_container"):
        return ContainerJobActivityResult()
    if name.endswith("create_container"):
        return ContainerJobActivityResult(containerRef="owned:3277")
    if name.endswith("observe_container"):
        return ContainerJobActivityResult(terminalState="succeeded", exitCode=0)
    if name.endswith("publish_evidence"):
        return ContainerJobActivityResult(
            logsRef="art:logs", artifactsRef="art:outputs"
        )
    return ContainerJobActivityResult()


@pytest.mark.asyncio
async def test_reconciled_container_recovers_launch_attestation_ref(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job = MoonMindContainerJobWorkflow()
    cleanup_request: ContainerJobActivityRequest | None = None

    async def activity(name, request):
        nonlocal cleanup_request
        if name == "container_job.create_container":
            raise AssertionError("create must be skipped for a reconciled container")
        if name == "container_job.cleanup":
            cleanup_request = request.model_copy(deep=True)
        if name.endswith("reconcile_container"):
            # A reconciled container carries its republished attestation ref.
            return ContainerJobActivityResult(
                containerRef="owned:reconciled",
                running=True,
                diagnosticsRef="artifact:recovered-attestation",
            )
        return _result_for(name)

    monkeypatch.setattr(job, "_activity", activity)
    result = await job.run(_input().model_dump(mode="json", by_alias=True))

    assert result["state"] == "succeeded"
    assert cleanup_request is not None
    assert (
        cleanup_request.egress_attestation_ref == "artifact:recovered-attestation"
    )


@pytest.mark.asyncio
async def test_workspace_volume_mount_survives_activity_boundaries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job = MoonMindContainerJobWorkflow()
    create_request: ContainerJobActivityRequest | None = None

    async def activity(name, request):
        nonlocal create_request
        if name == "container_job.create_container":
            create_request = request.model_copy(deep=True)
        return _result_for(name)

    monkeypatch.setattr(job, "_activity", activity)
    result = await job.run(_input().model_dump(mode="json", by_alias=True))

    assert result["state"] == "succeeded"
    assert create_request is not None
    assert create_request.resolved_workspace_volume_name == "agent_workspaces"
    assert create_request.resolved_workspace_volume_subpath == "run-1/repo"


@pytest.mark.asyncio
async def test_resolved_cache_refs_survive_activity_boundaries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job = MoonMindContainerJobWorkflow()
    publish_request: ContainerJobActivityRequest | None = None

    async def activity(name, request):
        nonlocal publish_request
        if name == "container_job.create_container":
            return ContainerJobActivityResult(
                containerRef="owned:3277",
                resolvedCacheRefs=("unreal-ccache", "unreal-ubt"),
            )
        if name == "container_job.publish_evidence":
            publish_request = request.model_copy(deep=True)
        return _result_for(name)

    monkeypatch.setattr(job, "_activity", activity)
    result = await job.run(_input().model_dump(mode="json", by_alias=True))

    assert result["state"] == "succeeded"
    assert publish_request is not None
    assert publish_request.resolved_cache_refs == (
        "unreal-ccache",
        "unreal-ubt",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("cancel_on", "expected"),
    [
        ("container_job.resolve_workspace", "canceled"),
        ("container_job.acquire_image", "canceled"),
        ("container_job.observe_container", "canceled"),
        ("container_job.publish_evidence", "succeeded"),
    ],
)
async def test_cancellation_during_each_lifecycle_phase(
    monkeypatch: pytest.MonkeyPatch, cancel_on: str, expected: str
) -> None:
    job = MoonMindContainerJobWorkflow()
    calls: list[str] = []

    async def activity(name, request):
        calls.append(name)
        if name == cancel_on:
            await job.cancel()
        return _result_for(name)

    monkeypatch.setattr(job, "_activity", activity)
    result = await job.run(_input().model_dump(mode="json", by_alias=True))
    assert result["state"] == expected
    assert calls.count("container_job.publish_evidence") == 1
    assert calls.count("container_job.cleanup") == 1
    if cancel_on == "container_job.observe_container":
        assert calls.count("container_job.stop_container") == 1


@pytest.mark.asyncio
async def test_timeout_stops_then_publishes_evidence_and_cleans_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job = MoonMindContainerJobWorkflow()
    calls: list[str] = []

    async def activity(name, request):
        calls.append(name)
        if name == "container_job.observe_container":
            raise TimeoutError
        return _result_for(name)

    monkeypatch.setattr(job, "_activity", activity)
    result = await job.run(_input().model_dump(mode="json", by_alias=True))
    assert result["state"] == "timed_out"
    assert result["terminal"]["failureClass"] == "timeout"
    assert calls.index("container_job.stop_container") < calls.index(
        "container_job.publish_evidence"
    )
    assert calls.index("container_job.publish_evidence") < calls.index(
        "container_job.cleanup"
    )


@pytest.mark.asyncio
async def test_primary_success_survives_publication_and_cleanup_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job = MoonMindContainerJobWorkflow()

    async def activity(name, request):
        if name in {"container_job.publish_evidence", "container_job.cleanup"}:
            raise RuntimeError("auxiliary failure")
        return _result_for(name)

    monkeypatch.setattr(job, "_activity", activity)
    result = await job.run(_input().model_dump(mode="json", by_alias=True))
    assert result["state"] == "succeeded"
    assert result["terminal"].get("failureClass") is None
    assert result["publication"]["state"] == "failed"
    assert result["cleanup"]["state"] == "failed"


@pytest.mark.asyncio
async def test_authorization_flows_to_acquire_image_and_failure_class_survives(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from moonmind.schemas.container_job_models import (
        ContainerJobBackendError,
        ContainerJobFailureClass,
    )

    job = MoonMindContainerJobWorkflow()
    seen: dict[str, object] = {}

    async def activity(name, request):
        if name == "container_job.acquire_image":
            seen["authorization"] = request.registry_authorization
            # Simulate a trusted-backend denial after the API authorized the job;
            # the specific failure class must reach the terminal outcome even
            # after crossing the (simulated) activity boundary.
            raise RuntimeError(
                "Activity task failed: "
                + str(
                    ContainerJobBackendError(
                        ContainerJobFailureClass.REGISTRY_AUTH_FAILED, "registry denied"
                    )
                )
            )
        return _result_for(name)

    monkeypatch.setattr(job, "_activity", activity)
    payload = _input().model_dump(mode="json", by_alias=True)
    payload["registryAuthorization"] = {
        "authorized": True,
        "registry": "ghcr.io",
        "repository": "org/app",
        "reference": "ghcr.io/org/app:1",
        "credentialRef": "db://ghcr",
        "scope": "org/*",
    }
    result = await job.run(payload)
    assert seen["authorization"] is not None
    assert seen["authorization"].credential_ref == "db://ghcr"
    assert result["state"] == "failed"
    assert result["terminal"]["failureClass"] == "registry_auth_failed"
    assert result["terminal"]["message"] == "registry denied"


@pytest.mark.asyncio
async def test_terminal_projection_carries_authoritative_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job = MoonMindContainerJobWorkflow()
    projections = []

    async def activity(name, request):
        if name == "container_job.project_status":
            projections.append(request.model_copy(deep=True))
        return _result_for(name)

    monkeypatch.setattr(job, "_activity", activity)
    result = await job.run(_input().model_dump(mode="json", by_alias=True))

    terminal = projections[-1]
    assert result["state"] == "succeeded"
    assert terminal.exit_code == 0
    assert terminal.publication.state == "succeeded"
    assert terminal.cleanup_outcome.state == "succeeded"
    assert terminal.logs_ref == "art:logs"
    assert terminal.artifacts_ref == "art:outputs"


@pytest.mark.asyncio
async def test_image_acquisition_failure_maps_to_granular_failure_class(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job = MoonMindContainerJobWorkflow()

    async def activity(name, request):
        if name == "container_job.acquire_image":
            # The trusted backend surfaces the class via the ApplicationError type.
            cause = ApplicationError("image absent", type="image_not_found")
            raise _wrapped_activity_error(cause)
        return _result_for(name)

    monkeypatch.setattr(job, "_activity", activity)
    result = await job.run(_input().model_dump(mode="json", by_alias=True))
    assert result["state"] == "failed"
    assert result["terminal"]["failureClass"] == "image_not_found"
    assert result["terminal"]["message"] == "image absent"


@pytest.mark.asyncio
async def test_in_flight_failure_history_retains_legacy_wrapper_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job = MoonMindContainerJobWorkflow()

    async def activity(name, request):
        if name == "container_job.acquire_image":
            raise _wrapped_activity_error(
                ApplicationError("image absent", type="image_not_found")
            )
        return _result_for(name)

    monkeypatch.setattr(job, "_activity", activity)
    monkeypatch.setattr(
        "moonmind.workflows.temporal.workflows.container_job._workflow_patch_enabled",
        lambda _patch_id: False,
    )
    result = await job.run(_input().model_dump(mode="json", by_alias=True))

    assert result["terminal"]["message"] == "Activity task failed"


@pytest.mark.asyncio
async def test_start_capacity_failure_maps_to_granular_failure_class(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job = MoonMindContainerJobWorkflow()

    async def activity(name, request):
        if name == "container_job.start_container":
            raise ApplicationError(
                "active memory budget exhausted",
                type="resource_limit_exceeded",
            )
        return _result_for(name)

    monkeypatch.setattr(job, "_activity", activity)
    result = await job.run(_input().model_dump(mode="json", by_alias=True))

    assert result["state"] == "failed"
    assert result["terminal"]["failureClass"] == "resource_limit_exceeded"


@pytest.mark.asyncio
async def test_workflow_emits_distinct_lifecycle_phases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The durable projection distinguishes each #3258 lifecycle phase."""

    job = MoonMindContainerJobWorkflow()
    states: list[str] = []

    async def activity(name, request):
        if name == "container_job.project_status":
            value = request.state
            states.append(getattr(value, "value", value))
        return _result_for(name)

    monkeypatch.setattr(job, "_activity", activity)
    result = await job.run(_input().model_dump(mode="json", by_alias=True))
    assert result["state"] == "succeeded"

    # Every distinct phase requested "at least" by the issue must be emitted, in
    # order, as its own monotonic status projection.
    expected_order = [
        "resolving_workspace",
        "acquiring_image",
        "starting",
        "running",
        "publishing_artifacts",
        "cleaning_up",
        "succeeded",
    ]
    positions = [states.index(phase) for phase in expected_order]
    assert positions == sorted(positions), states


def _observe_running_then_succeed(polls: int):
    """Report a running container for ``polls`` observations, then success."""

    observed = 0

    def observe() -> ContainerJobActivityResult:
        nonlocal observed
        observed += 1
        if observed <= polls:
            return ContainerJobActivityResult(
                running=True, logCursor=f"cursor-{observed}"
            )
        return ContainerJobActivityResult(terminalState="succeeded", exitCode=0)

    return observe


async def _run_long_observation(
    monkeypatch: pytest.MonkeyPatch,
    *,
    polls: int,
    bounded_history: bool = True,
    failing_projections: int = 0,
) -> tuple[dict, list[str], list[str], list[float]]:
    from moonmind.workflows.temporal.workflows import container_job as module

    job = MoonMindContainerJobWorkflow()
    observe = _observe_running_then_succeed(polls)
    calls: list[str] = []
    states: list[str] = []
    waits: list[float] = []
    remaining_failures = failing_projections

    async def activity(name, request):
        nonlocal remaining_failures
        calls.append(name)
        if name == "container_job.project_status":
            states.append(getattr(request.state, "value", request.state))
            if request.state == "running" and remaining_failures:
                remaining_failures -= 1
                raise RuntimeError("projection store unavailable")
        if name == "container_job.observe_container":
            return observe()
        return _result_for(name)

    async def wait(_condition, *, timeout):
        waits.append(timeout.total_seconds())
        raise TimeoutError

    if not bounded_history:
        original = module._workflow_patch_enabled
        monkeypatch.setattr(
            module,
            "_workflow_patch_enabled",
            lambda patch: (
                False
                if patch == module.CONTAINER_JOB_BOUNDED_OBSERVE_HISTORY_PATCH
                else original(patch)
            ),
        )
    monkeypatch.setattr(job, "_activity", activity)
    monkeypatch.setattr(module.workflow, "wait_condition", wait)
    result = await job.run(_input().model_dump(mode="json", by_alias=True))
    return result, calls, states, waits


@pytest.mark.asyncio
async def test_unchanged_running_observation_issues_no_projection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result, calls, states, _ = await _run_long_observation(monkeypatch, polls=5)

    assert result["state"] == "succeeded"
    assert calls.count("container_job.observe_container") == 6
    # RUNNING is projected when the job enters it; the five unchanged
    # observations that follow write nothing.
    assert states.count("running") == 1
    assert states[-1] == "succeeded"


@pytest.mark.asyncio
async def test_retained_history_keeps_its_per_poll_running_projection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result, calls, states, waits = await _run_long_observation(
        monkeypatch, polls=5, bounded_history=False
    )

    assert result["state"] == "succeeded"
    assert states.count("running") == calls.count("container_job.observe_container")
    assert waits == [1.0] * 5


@pytest.mark.asyncio
async def test_failed_running_projection_is_written_on_the_next_poll(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result, calls, states, _ = await _run_long_observation(
        monkeypatch, polls=5, failing_projections=1
    )

    assert result["state"] == "succeeded"
    assert states.count("running") == 2
    # The lost write still marks the terminal snapshot for repair.
    assert "container_job.repair_projection" in calls


def test_observe_interval_grows_with_running_time_within_contract_bounds() -> None:
    from moonmind.workflows.temporal.workflows.container_job import (
        _observe_interval_seconds,
    )

    assert _observe_interval_seconds(10, 0) == 10
    assert _observe_interval_seconds(10, 600) == 10
    assert _observe_interval_seconds(10, 3600) == 60
    assert _observe_interval_seconds(10, 86400) == 300
    assert _observe_interval_seconds(300, 0) == 300

    # A job polled for its maximum 24-hour timeout stays far below
    # Temporal's 51,200-event history limit (8,640 polls before).
    running = polls = 0
    while running < 86400:
        running += _observe_interval_seconds(10, running)
        polls += 1
    assert polls < 600


@pytest.mark.asyncio
async def test_long_job_waits_longer_between_observations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, _, waits = await _run_long_observation(monkeypatch, polls=400)

    assert waits[:60] == [1.0] * 60
    assert waits == sorted(waits)
    assert waits[-1] > 60


@pytest.mark.asyncio
async def test_workspace_failure_projects_workspace_not_visible(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job = MoonMindContainerJobWorkflow()
    states: list[str] = []

    async def activity(name, request):
        if name == "container_job.project_status":
            value = request.state
            states.append(getattr(value, "value", value))
        if name == "container_job.resolve_workspace":
            raise ApplicationError("workspace missing", type="workspace")
        return _result_for(name)

    monkeypatch.setattr(job, "_activity", activity)
    result = await job.run(_input().model_dump(mode="json", by_alias=True))

    assert result["state"] == "failed"
    assert result["terminal"]["failureClass"] == "workspace"
    assert "workspace_not_visible" in states


@pytest.mark.asyncio
async def test_terminal_projection_carries_timing_and_events(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job = MoonMindContainerJobWorkflow()
    projections = []

    async def activity(name, request):
        if name == "container_job.project_status":
            projections.append(request.model_copy(deep=True))
        if name == "container_job.observe_container":
            return ContainerJobActivityResult(
                terminalState="succeeded",
                exitCode=0,
                startedAt="2024-01-01T00:00:01+00:00",
                finishedAt="2024-01-01T00:00:03+00:00",
                durationMs=2000,
                logCursor="2024-01-01T00:00:03+00:00|3",
            )
        if name == "container_job.publish_evidence":
            return ContainerJobActivityResult(
                logsRef="art:logs",
                artifactsRef="art:manifest",
                diagnosticsRef="art:diagnostics",
                eventsRef="art:events",
            )
        return _result_for(name)

    monkeypatch.setattr(job, "_activity", activity)
    await job.run(_input().model_dump(mode="json", by_alias=True))

    terminal = projections[-1]
    assert terminal.duration_ms == 2000
    assert terminal.started_at is not None
    assert terminal.finished_at is not None
    assert terminal.events_ref == "art:events"
    assert terminal.publication.diagnostics_ref == "art:diagnostics"


@pytest.mark.asyncio
async def test_terminal_projection_carries_post_cleanup_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job = MoonMindContainerJobWorkflow()
    projections = []

    async def activity(name, request):
        if name == "container_job.project_status":
            projections.append(request.model_copy(deep=True))
        if name == "container_job.publish_evidence":
            assert request.egress_attestation_ref == "art:running-attestation"
            return ContainerJobActivityResult(diagnosticsRef="art:runtime")
        if name == "container_job.create_container":
            return ContainerJobActivityResult(
                containerRef="owned:3277",
                diagnosticsRef="art:launch-attestation",
            )
        if name == "container_job.start_container":
            assert request.egress_attestation_ref == "art:launch-attestation"
            return ContainerJobActivityResult(
                containerRef="owned:3277",
                running=True,
                diagnosticsRef="art:running-attestation",
            )
        if name == "container_job.cleanup":
            assert request.publication.diagnostics_ref == "art:runtime"
            assert request.egress_attestation_ref == "art:running-attestation"
            return ContainerJobActivityResult(diagnosticsRef="art:lifecycle")
        return _result_for(name)

    monkeypatch.setattr(job, "_activity", activity)
    result = await job.run(_input().model_dump(mode="json", by_alias=True))

    assert result["cleanup"] == {
        "state": "succeeded",
        "diagnosticsRef": "art:lifecycle",
    }
    assert projections[-1].cleanup_outcome.diagnostics_ref == "art:lifecycle"
    assert projections[-1].egress_attestation_ref == "art:running-attestation"


@pytest.mark.asyncio
async def test_terminal_projection_preserves_failed_cleanup_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job = MoonMindContainerJobWorkflow()
    projections = []

    async def activity(name, request):
        if name == "container_job.project_status":
            projections.append(request.model_copy(deep=True))
        if name == "container_job.cleanup":
            return ContainerJobActivityResult(
                diagnosticsRef="art:failed-lifecycle", cleanupSucceeded=False
            )
        return _result_for(name)

    monkeypatch.setattr(job, "_activity", activity)
    result = await job.run(_input().model_dump(mode="json", by_alias=True))

    assert result["cleanup"] == {
        "state": "failed",
        "diagnosticsRef": "art:failed-lifecycle",
    }
    assert projections[-1].cleanup_outcome.diagnostics_ref == "art:failed-lifecycle"


def test_pre_egress_lifecycle_activity_payload_remains_compatible() -> None:
    legacy = ContainerJobActivityResult.model_validate(
        {"contractVersion": "v1", "diagnosticsRef": "art:legacy-cleanup"}
    )

    assert legacy.cleanup_succeeded is None
    assert legacy.model_dump(by_alias=True, exclude_none=True) == {
        "contractVersion": "v1",
        "resolvedCacheRefs": (),
        "diagnosticsRef": "art:legacy-cleanup",
    }


@pytest.mark.asyncio
async def test_image_observation_threads_into_terminal_projection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job = MoonMindContainerJobWorkflow()
    projections = []
    digest = "sha256:" + "d" * 64

    async def activity(name, request):
        if name == "container_job.project_status":
            projections.append(request.model_copy(deep=True))
        if name == "container_job.acquire_image":
            return ContainerJobActivityResult(
                resolvedImageRef=digest,
                imageObservation=ImageObservation(
                    requestedReference="python:3.13",
                    resolvedDigest=digest,
                    cachePresent=False,
                    cacheHit=False,
                    pullLockWaitMs=12,
                    pullDurationMs=345,
                ),
            )
        return _result_for(name)

    monkeypatch.setattr(job, "_activity", activity)
    await job.run(_input().model_dump(mode="json", by_alias=True))

    terminal = projections[-1]
    assert terminal.image_observation is not None
    assert terminal.image_observation.resolved_digest == digest
    assert terminal.image_observation.pull_duration_ms == 345
    assert terminal.image_observation.pull_lock_wait_ms == 12


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_capacity_wait_preserves_job_and_resolved_grant(monkeypatch, cancel):
    from moonmind.schemas.container_job_models import ResourceLimits
    from moonmind.workflows.temporal.workflows import container_job as module

    job = MoonMindContainerJobWorkflow()
    starts = []
    publications = []
    states = []

    async def execute(name, request):
        if name.endswith("start_container"):
            starts.append(request.model_dump(by_alias=True, exclude_none=True))
            if len(starts) == 1:
                # Round-trip the compact production contract consumed by the workflow.
                return ContainerJobActivityResult.model_validate(
                    {
                        "capacityWait": (
                            "Waiting for a container-job slot. "
                            "The configured limit is 1."
                        )
                    }
                )
            return ContainerJobActivityResult(
                running=True,
                resolvedResources=ResourceLimits(cpuMillis=2000, memoryMiB=4096),
            )
        if name.endswith("project_status"):
            states.append(request.state)
        if name.endswith("publish_evidence"):
            publications.append(request.model_copy(deep=True))
        return _result_for(name)

    async def wait(*args, **kwargs):
        if cancel:
            await job.cancel()
        else:
            raise TimeoutError

    monkeypatch.setattr(job, "_activity", execute)
    monkeypatch.setattr(module.workflow, "wait_condition", wait)
    result = await job.run(_input().model_dump(mode="json", by_alias=True))
    assert result["state"] == ("canceled" if cancel else "succeeded")
    assert "waiting_for_capacity" in states
    assert len(starts) == (1 if cancel else 2)
    if not cancel:
        assert starts[0]["request"] == starts[1]["request"]
        assert starts[0]["ownershipToken"] == starts[1]["ownershipToken"]
        assert publications[0].resolved_resources.memory_mib == 4096
        assert publications[0].resolved_resources.cpu_millis == 2000


@pytest.mark.asyncio
async def test_historical_workflow_keeps_fixed_admission_path(monkeypatch):
    from moonmind.workflows.temporal.workflows import container_job as module

    job = MoonMindContainerJobWorkflow()
    requests = []

    async def execute(name, request):
        requests.append(request.model_copy(deep=True))
        return _result_for(name)

    monkeypatch.setattr(module, "_workflow_patch_enabled", lambda patch: False)
    monkeypatch.setattr(job, "_activity", execute)
    assert (await job.run(_input().model_dump(mode="json", by_alias=True)))[
        "state"
    ] == "succeeded"
    assert all(not item.wait_for_capacity for item in requests)


def _legacy_workflow_input() -> ContainerJobWorkflowInput:
    """An already-admitted pre-upgrade request: shared-pool CPU + memory range."""

    raw = _input().model_dump(mode="json", by_alias=True)
    raw["request"]["spec"]["resources"] = {
        "cpuMillis": 0,
        "memoryMiB": 4096,
        "minimumMemoryMiB": 2048,
    }
    return ContainerJobWorkflowInput.model_validate(raw)


@pytest.mark.asyncio
async def test_legacy_successor_reconcile_none_reaches_real_terminal_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MoonLadderStudios/MoonMind#4456: reconcile-none executes the successor.

    The workflow reconciles before create; when no container exists, create
    resolves the deterministic fixed-resource successor and the waiter
    receives that execution's real terminal result, not a replan message.
    """

    from moonmind.schemas.container_job_models import ResourceLimits

    job = MoonMindContainerJobWorkflow()
    calls: list[str] = []
    create_requests: list[ContainerJobActivityRequest] = []

    async def activity(name, request):
        calls.append(name)
        if name == "container_job.reconcile_container":
            return ContainerJobActivityResult(running=False)
        if name == "container_job.create_container":
            create_requests.append(request.model_copy(deep=True))
            return ContainerJobActivityResult(
                containerRef="owned:legacy-successor",
                resolvedResources=ResourceLimits(cpuMillis=2000, memoryMiB=4096),
            )
        if name == "container_job.start_container":
            return ContainerJobActivityResult(
                running=True,
                resolvedResources=ResourceLimits(cpuMillis=2000, memoryMiB=4096),
            )
        return _result_for(name)

    monkeypatch.setattr(job, "_activity", activity)
    result = await job.run(
        _legacy_workflow_input().model_dump(mode="json", by_alias=True)
    )

    assert result["state"] == "succeeded"
    assert result["terminal"].get("failureClass") is None
    assert calls.index("container_job.reconcile_container") < calls.index(
        "container_job.create_container"
    )
    assert create_requests, "create must run when reconcile found no container"
    # The original historical request is preserved at the workflow boundary;
    # only the resolved successor resources become explicit.
    assert create_requests[0].request.spec.resources.cpu_millis == 0
    assert create_requests[0].request.spec.resources.minimum_memory_mib == 2048


@pytest.mark.asyncio
async def test_legacy_successor_reconciled_container_skips_create_and_observes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MoonLadderStudios/MoonMind#4456: a completed container is observed, not rerun."""

    job = MoonMindContainerJobWorkflow()

    async def activity(name, request):
        if name == "container_job.create_container":
            raise AssertionError("create must be skipped for a reconciled container")
        if name == "container_job.reconcile_container":
            return ContainerJobActivityResult(
                containerRef="owned:legacy-successor",
                running=True,
            )
        return _result_for(name)

    monkeypatch.setattr(job, "_activity", activity)
    result = await job.run(
        _legacy_workflow_input().model_dump(mode="json", by_alias=True)
    )
    assert result["state"] == "succeeded"


@pytest.mark.asyncio
async def test_legacy_successor_cancellation_follows_active_continuation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MoonLadderStudios/MoonMind#4456: cancel follows the successor continuation."""

    job = MoonMindContainerJobWorkflow()
    calls: list[str] = []

    async def activity(name, request):
        calls.append(name)
        if name == "container_job.observe_container":
            await job.cancel()
        return _result_for(name)

    monkeypatch.setattr(job, "_activity", activity)
    result = await job.run(
        _legacy_workflow_input().model_dump(mode="json", by_alias=True)
    )

    assert result["state"] == "canceled"
    assert calls.count("container_job.stop_container") == 1


@pytest.mark.asyncio
async def test_legacy_and_explicit_histories_stay_decodable_for_replay() -> None:
    """MoonLadderStudios/MoonMind#4456: old and new histories replay.

    Representative retained documents (zero CPU, memory range, explicit) all
    validate through the same workflow-input contract, so replay never needs
    to rewrite historical evidence to look current.
    """

    legacy = _legacy_workflow_input()
    assert legacy.request.spec.resources.cpu_millis == 0
    assert legacy.request.spec.resources.minimum_memory_mib == 2048

    explicit = _input()
    assert explicit.request.spec.resources.cpu_millis == 1000
    assert explicit.request.spec.resources.minimum_memory_mib is None

    round_tripped = ContainerJobWorkflowInput.model_validate(
        legacy.model_dump(mode="json", by_alias=True)
    )
    assert (
        round_tripped.request.spec.resources.minimum_memory_mib == 2048
    )


@pytest.mark.asyncio
async def test_legacy_successor_executes_through_real_backend_activities(
    tmp_path,
) -> None:
    """MoonLadderStudios/MoonMind#4456: real activity composition for a legacy retry.

    Resolve/acquire/reconcile/create/start/observe run against the real
    Docker backend (recording runner). Reconcile finds no container, create
    executes the fixed-resource successor, and observe reports the real
    terminal result delivered to the waiting parent.
    """

    from moonmind.workflows.temporal.activity_runtime import (
        TemporalAgentRuntimeActivities,
    )
    from moonmind.workflows.temporal.container_job_backend import (
        DockerContainerJobBackend,
    )

    workspace = tmp_path / "art_workspace"
    workspace.mkdir()
    commands: list[tuple[str, ...]] = []

    async def runner(args):
        args = tuple(args)
        commands.append(args)
        if args[:2] == ("image", "inspect"):
            return 0, b"sha256:" + b"a" * 64, b""
        if args[0] == "info":
            return 0, f"{10 * 1024**3}\t16".encode(), b""
        if args[0] == "ps":
            return 0, b"", b""
        if args[:2] == ("inspect", "--format"):
            if args[2] == "{{json .Config.Labels}}":
                if "--type" not in args or args[args.index("--type") + 1] != "container":
                    return 1, b"", b"Error response from daemon: 403 Forbidden"
                return 1, b"", b"Error: No such object: moonmind-container-job"
            if args[2] == "{{json .State}}":
                return 0, b'{"Running":false,"ExitCode":0}', b""
            return 1, b"", b"missing"
        if args[0] == "logs":
            return 0, b"completed", b""
        return 0, b"", b""

    backend = DockerContainerJobBackend(workspace_root=tmp_path, command_runner=runner)
    activities = TemporalAgentRuntimeActivities(container_job_backend=backend)
    legacy = _legacy_workflow_input()
    payload = {
        "jobId": legacy.job_id,
        "ownershipToken": legacy.ownership_token,
        "request": legacy.request.model_dump(mode="json", by_alias=True),
    }
    resolved = await activities.container_job_resolve_workspace(payload)
    payload["resolvedWorkspaceRef"] = resolved["resolvedWorkspaceRef"]
    image = await activities.container_job_acquire_image(payload)
    payload["resolvedImageRef"] = image["resolvedImageRef"]
    reconciliation = await activities.container_job_reconcile_container(payload)
    assert "containerRef" not in reconciliation
    created = await activities.container_job_create_container(payload)
    assert created["containerRef"]
    assert created["resolvedResources"]["cpuMillis"] == 2000
    assert "minimumMemoryMiB" not in created["resolvedResources"]
    # The persisted original is never rewritten to look current.
    assert payload["request"]["spec"]["resources"]["cpuMillis"] == 0
    payload["containerRef"] = created["containerRef"]
    await activities.container_job_start_container(payload)
    observed = await activities.container_job_observe_container(payload)
    assert observed["terminalState"] == "succeeded"
    create = next(c for c in commands if c[0] == "create")
    assert create[create.index("--cpus") + 1] == "2.0"


@pytest.mark.asyncio
async def test_assessment_authority_denial_stops_before_evidence(monkeypatch):
    job = MoonMindContainerJobWorkflow()
    calls = []

    async def activity(name, request):
        calls.append(name)
        if name == "container_job.observe_container":
            raise ApplicationError(
                "assessment was revoked",
                type="assessment_authority_denied",
                non_retryable=True,
            )
        return _result_for(name)

    monkeypatch.setattr(job, "_activity", activity)
    result = await job.run(_input().model_dump(mode="json", by_alias=True))
    assert result["terminal"]["failureClass"] == "assessment_authority_denied"
    assert calls.index("container_job.stop_container") < calls.index(
        "container_job.publish_evidence"
    )
    assert calls.index("container_job.publish_evidence") < calls.index(
        "container_job.remove_container"
    )


@pytest.mark.asyncio
async def test_actual_start_is_inside_authority_guard_and_finished_is_not_repeated(
    tmp_path, monkeypatch
):
    from contextlib import asynccontextmanager
    from datetime import UTC, datetime, timedelta

    guard_held = False
    calls = []
    denied = False

    @asynccontextmanager
    async def authority(request, live):
        nonlocal guard_held
        if denied and live:
            raise ContainerJobBackendError(
                ContainerJobFailureClass.ASSESSMENT_AUTHORITY_DENIED, "revoked"
            )
        guard_held = True
        try:
            yield datetime.now(UTC) + timedelta(seconds=30)
        finally:
            guard_held = False

    async def daemon(argv):
        calls.append(argv)
        if argv[0] == "start":
            assert guard_held
        return 0, b"", b""

    backend = DockerContainerJobBackend(
        workspace_root=tmp_path, command_runner=daemon, assessment_authority=authority
    )
    request = ContainerJobActivityRequest(
        jobId=JOB_ID,
        ownershipToken="owned",
        request=_input().request,
        containerRef="fixture",
    )
    monkeypatch.setattr(
        backend, "_container_states", AsyncMock(return_value={"fixture": "created"})
    )
    monkeypatch.setattr(
        backend, "_acquire_capacity_lock", AsyncMock(return_value="lease")
    )
    monkeypatch.setattr(backend._capacity_lock, "release", AsyncMock())
    monkeypatch.setattr(backend, "_admit_job_slot", AsyncMock())
    await backend.start_container(request)
    assert [c for c in calls if c[0] == "start"] == [("start", "fixture")]
    calls.clear()
    denied = True
    with pytest.raises(ContainerJobBackendError, match="revoked"):
        await backend.start_container(request)
    assert not any(c[0] == "start" for c in calls)
    monkeypatch.setattr(
        backend, "_container_states", AsyncMock(return_value={"fixture": "exited"})
    )
    await backend.start_container(request)
    assert not any(c[0] == "start" for c in calls)


@pytest.mark.asyncio
async def test_unconfirmed_assessment_stop_preserves_owned_work(monkeypatch):
    job = MoonMindContainerJobWorkflow()
    calls = []

    async def activity(name, request):
        calls.append(name)
        if name == "container_job.observe_container":
            raise ApplicationError(
                "assessment was revoked",
                type="assessment_authority_denied",
                non_retryable=True,
            )
        if name == "container_job.stop_container":
            raise RuntimeError("daemon unavailable")
        return _result_for(name)

    monkeypatch.setattr(job, "_activity", activity)
    result = await job.run(_input().model_dump(mode="json", by_alias=True))
    assert "container_job.publish_evidence" in calls
    assert "container_job.remove_container" not in calls
    assert "container_job.cleanup" not in calls
    assert result["cleanup"]["state"] == "failed"
    assert "shutdown is unconfirmed" in result["terminal"]["message"]


@pytest.mark.asyncio
async def test_reconciled_assessment_denial_keeps_container_for_evidence(monkeypatch):
    job = MoonMindContainerJobWorkflow()
    calls = []

    async def activity(name, request):
        calls.append(name)
        if name == "container_job.reconcile_container":
            return {
                "containerRef": "saved-owned-container",
                "assessmentAuthorityDenial": "revoked",
            }
        if name == "container_job.publish_evidence":
            assert request.container_ref == "saved-owned-container"
        return _result_for(name)

    async def typed_activity(name, request):
        from moonmind.schemas.container_job_models import ContainerJobActivityResult

        return ContainerJobActivityResult.model_validate(await activity(name, request))

    monkeypatch.setattr(job, "_activity", typed_activity)
    result = await job.run(_input().model_dump(mode="json", by_alias=True))
    assert result["terminal"]["failureClass"] == "assessment_authority_denied"
    assert "container_job.start_container" not in calls
    assert calls.index("container_job.stop_container") < calls.index(
        "container_job.publish_evidence"
    )


@pytest.mark.asyncio
async def test_backend_reconcile_returns_owned_ref_when_revoked(tmp_path, monkeypatch):
    from contextlib import asynccontextmanager

    from moonmind.schemas.container_job_models import ContainerJobActivityResult

    @asynccontextmanager
    async def authority(request, live):
        if live:
            raise ContainerJobBackendError(
                ContainerJobFailureClass.ASSESSMENT_AUTHORITY_DENIED, "revoked"
            )
        yield None

    backend = DockerContainerJobBackend(
        workspace_root=tmp_path,
        command_runner=AsyncMock(return_value=(0, b"true", b"")),
        assessment_authority=authority,
    )
    request = ContainerJobActivityRequest(
        jobId=JOB_ID, ownershipToken="owned", request=_input().request
    )
    monkeypatch.setattr(
        backend, "_reject_ownership_collision", AsyncMock(return_value="owned")
    )
    monkeypatch.setattr(
        backend,
        "stop_container",
        AsyncMock(return_value=ContainerJobActivityResult(running=False)),
    )
    result = await backend.reconcile_container(request)
    assert result.container_ref == backend._name(request)
    assert result.assessment_authority_denial == "revoked"
    backend.stop_container.assert_awaited_once()

@pytest.mark.asyncio
async def test_expiry_during_authority_lock_acquisition_cannot_start(
    tmp_path, monkeypatch
):
    from contextlib import asynccontextmanager
    from datetime import UTC, datetime, timedelta

    @asynccontextmanager
    async def authority(request, live):
        yield datetime.now(UTC) - timedelta(seconds=1)

    daemon = AsyncMock(return_value=(0, b"", b""))
    backend = DockerContainerJobBackend(
        workspace_root=tmp_path, command_runner=daemon, assessment_authority=authority
    )
    request = ContainerJobActivityRequest(
        jobId=JOB_ID,
        ownershipToken="owned",
        request=_input().request,
        containerRef="fixture",
    )
    monkeypatch.setattr(
        backend, "_container_states", AsyncMock(return_value={"fixture": "created"})
    )
    monkeypatch.setattr(
        backend, "_acquire_capacity_lock", AsyncMock(return_value="lease")
    )
    monkeypatch.setattr(backend._capacity_lock, "release", AsyncMock())
    monkeypatch.setattr(backend, "_admit_job_slot", AsyncMock())
    with pytest.raises(ContainerJobBackendError, match="deadline"):
        await backend.start_container(request)
    assert not any(call.args[0][0] == "start" for call in daemon.await_args_list)

@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_image_acquisition_waits_for_storage_before_container_creation(monkeypatch, cancel):
    from moonmind.workflows.temporal.workflows import container_job as module

    job = MoonMindContainerJobWorkflow()
    calls = []
    states = []
    async def execute(name, request):
        calls.append(name)
        if name.endswith("acquire_image") and calls.count(name) == 1:
            return ContainerJobActivityResult(capacityWait="Waiting for local storage headroom")
        if name.endswith("project_status"):
            states.append(request.state)
        return _result_for(name)

    async def wait(*args, **kwargs):
        assert "container_job.create_container" not in calls
        if cancel:
            await job.cancel()
        else:
            raise TimeoutError

    monkeypatch.setattr(job, "_activity", execute)
    monkeypatch.setattr(module.workflow, "wait_condition", wait)
    result = await job.run(_input().model_dump(mode="json", by_alias=True))
    assert result["state"] == ("canceled" if cancel else "succeeded")
    assert "waiting_for_capacity" in states
    assert calls.count("container_job.acquire_image") == (1 if cancel else 2)
    assert ("container_job.create_container" in calls) is not cancel

@pytest.mark.asyncio
async def test_docker_backend_defers_before_any_image_operation(tmp_path, monkeypatch):
    from moonmind.workflows.temporal.runtime import docker_storage_maintenance as storage

    monkeypatch.setenv("MOONMIND_AGENT_RUNTIME_STORE", str(tmp_path))
    monkeypatch.setattr(
        storage, "observe_storage_pressure",
        lambda: storage.StoragePressureObservation(
            workspace=storage.DiskUsageSnapshot(1000, 200, 800),
            host=storage.DiskUsageSnapshot(1000, 1000, 0),
            host_observation="observed", limiting_filesystem="host",
            warning=True, critical=True, workspace_critical=False, host_critical=True,
        ),
    )
    runner = AsyncMock(side_effect=AssertionError("Unexpected Docker image operation"))
    backend = DockerContainerJobBackend(workspace_root=tmp_path, command_runner=runner)
    monkeypatch.setattr(backend, "_reject_ownership_collision", AsyncMock(return_value=None))
    request = _activity_request(_input())
    request.resolved_workspace_ref = str(tmp_path)
    request.wait_for_capacity = True

    result = await backend.acquire_image(request)
    assert result.capacity_wait and "host free bytes=0" in result.capacity_wait
    runner.assert_not_awaited()


@pytest.mark.asyncio
async def test_reconciled_cache_denial_keeps_owned_container_for_evidence(monkeypatch):
    job = MoonMindContainerJobWorkflow()
    calls = []

    async def typed_activity(name, request):
        from moonmind.schemas.container_job_models import ContainerJobActivityResult
        calls.append(name)
        if name == "container_job.reconcile_container":
            return ContainerJobActivityResult.model_validate({"containerRef": "saved-owned-container", "cacheDenial": "changed"})
        if name == "container_job.publish_evidence":
            assert request.container_ref == "saved-owned-container"
        return ContainerJobActivityResult.model_validate(_result_for(name))

    monkeypatch.setattr(job, "_activity", typed_activity)
    result = await job.run(_input().model_dump(mode="json", by_alias=True))
    assert result["terminal"]["failureClass"] == "cache_unavailable"
    assert "container_job.start_container" not in calls
    assert calls.index("container_job.stop_container") < calls.index("container_job.publish_evidence") < calls.index("container_job.remove_container")


@pytest.mark.asyncio
async def test_backend_reconcile_returns_owned_ref_on_cache_denial(tmp_path, monkeypatch):
    backend = DockerContainerJobBackend(workspace_root=tmp_path, command_runner=AsyncMock(return_value=(0, b"true", b"")))
    request = ContainerJobActivityRequest(jobId=JOB_ID, ownershipToken="owned", request=_input().request)
    from moonmind.schemas.container_job_models import CacheMount
    request.request.spec.caches = [CacheMount(cacheRef="cache", target="/cache", compatibilityVersion="v1")]
    monkeypatch.setattr(backend, "_reject_ownership_collision", AsyncMock(return_value="owned"))
    monkeypatch.setattr(backend, "_recover_versioned_cache_mounts", AsyncMock(side_effect=ContainerJobBackendError(ContainerJobFailureClass.CACHE_UNAVAILABLE, "changed")))
    result = await backend.reconcile_container(request)
    assert result.container_ref == backend._name(request)
    assert result.cache_denial == "changed"
