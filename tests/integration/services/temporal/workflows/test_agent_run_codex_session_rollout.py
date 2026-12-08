from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError
from temporalio import activity as _activity
from temporalio import workflow
from temporalio.client import WorkflowExecutionStatus
from temporalio.service import RPCError, RPCStatusCode
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, UnsandboxedWorkflowRunner, Worker

from moonmind.config.settings import settings
from moonmind.schemas.agent_runtime_models import AgentExecutionRequest, AgentRunResult
from moonmind.schemas.managed_session_models import (
    CodexManagedSessionArtifactsPublication,
    CodexManagedSessionBinding,
    CodexManagedSessionHandle,
    CodexManagedSessionSnapshot,
    CodexManagedSessionSummary,
    CodexManagedSessionTurnResponse,
    FetchCodexManagedSessionSummaryRequest,
    LaunchCodexManagedSessionRequest,
    PublishCodexManagedSessionArtifactsRequest,
    SendCodexManagedSessionTurnRequest,
)
from moonmind.workflows.temporal.activity_runtime import TemporalAgentRuntimeActivities
from moonmind.workflows.temporal.runtime.store import ManagedRunStore
from moonmind.workflows.temporal.workflows import agent_run as agent_run_module
from moonmind.workflows.temporal.workflows.agent_run import MoonMindAgentRun
from tests.support.temporal_guards import forbid_run_store_io_in_workflow_tasks

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.integration_ci]


async def _shutdown_fixture_workflow(handle, signal) -> None:
    """Acknowledge only a verified successful close racing the shutdown RPC."""
    try:
        await handle.signal(signal)
    except RPCError as error:
        if error.status != RPCStatusCode.NOT_FOUND:
            raise
        status = (await handle.describe()).status
        if status != WorkflowExecutionStatus.COMPLETED:
            error.add_note(f"Fixture shutdown refused: workflow status={status.name}")
            if status in {
                WorkflowExecutionStatus.FAILED,
                WorkflowExecutionStatus.CANCELED,
                WorkflowExecutionStatus.TERMINATED,
                WorkflowExecutionStatus.TIMED_OUT,
            }:
                # Preserve the shutdown failure, with the actual terminal cause.
                # Never await results for a still-running fixture, and bound even
                # terminal history reads in case the test server becomes unhealthy.
                try:
                    await asyncio.wait_for(handle.result(), timeout=5)
                except Exception as terminal_error:
                    raise error from terminal_error
            raise
    # A failed, canceled or unreadable result must still fail teardown.
    await handle.result()


@workflow.defn(name="MoonMind.ProviderProfileManager")
class MockProviderProfileManager:
    def __init__(self) -> None:
        self._shutdown = False
        self.pending_requests: list[dict[str, Any]] = []
        self._leases: dict[str, str] = {}

    @workflow.signal
    def request_slot(self, payload: dict[str, Any]) -> None:
        self.pending_requests.append(dict(payload))

    @workflow.signal
    def release_slot(self, payload: dict[str, Any]) -> None:
        requester_id = payload.get("requester_workflow_id")
        if not isinstance(requester_id, str):
            return
        for profile_id, workflow_id in list(self._leases.items()):
            if workflow_id == requester_id:
                del self._leases[profile_id]

    @workflow.signal
    def report_cooldown(self, payload: dict[str, Any]) -> None:
        del payload

    @workflow.signal
    def sync_profiles(self, payload: dict[str, Any]) -> None:
        del payload

    @workflow.signal
    def shutdown(self) -> None:
        self._shutdown = True

    @workflow.run
    async def run(self, input_payload: dict[str, Any]) -> dict[str, Any]:
        del input_payload
        while not self._shutdown:
            await workflow.wait_condition(
                lambda: bool(self.pending_requests) or self._shutdown
            )
            while self.pending_requests:
                request = self.pending_requests.pop(0)
                profile_id = str(
                    request.get("execution_profile_ref")
                    or request.get("profile_id")
                    or "default-managed"
                ).strip()
                requester_id = str(request["requester_workflow_id"])
                self._leases[profile_id] = requester_id
                handle = workflow.get_external_workflow_handle(requester_id)
                try:
                    await handle.signal("slot_assigned", {"profile_id": profile_id})
                except Exception:
                    # Like the real manager: a requester that re-requested and
                    # then closed no longer holds the lease.
                    if self._leases.get(profile_id) == requester_id:
                        del self._leases[profile_id]
        return {}

@workflow.defn(name="DummyCodexSessionWorkflow")
class DummyCodexSessionWorkflow:
    def __init__(self) -> None:
        self._status: dict[str, Any] = {
            "status": "active",
            "binding": None,
            "containerId": None,
            "threadId": None,
            "activeTurnId": None,
            "terminationRequested": False,
        }
        self._shutdown = False

    @workflow.signal
    def attach_runtime_handles(self, payload: dict[str, Any]) -> None:
        self._status.update(dict(payload))

    @workflow.signal
    def shutdown(self) -> None:
        self._shutdown = True

    @workflow.query
    def get_status(self) -> dict[str, Any]:
        return dict(self._status)

    @workflow.run
    async def run(self, binding_payload: dict[str, Any]) -> dict[str, Any]:
        self._status["binding"] = dict(binding_payload)
        await workflow.wait_condition(lambda: self._shutdown)
        return dict(self._status)

@_activity.defn(name="agent_runtime.publish_artifacts")
async def mock_publish_artifacts(
    result: AgentRunResult | None = None,
) -> AgentRunResult | None:
    return result

@_activity.defn(name="agent_runtime.cancel")
async def mock_cancel(request: dict[str, Any]) -> dict[str, Any]:
    return {
        "runId": request.get("run_id", "unknown"),
        "agentKind": request.get("agent_kind", "managed"),
        "agentId": request.get("agent_id", "codex"),
        "status": "canceled",
    }

@_activity.defn(name="provider_profile.list")
async def mock_provider_profile_list(request: dict[str, Any]) -> dict[str, Any]:
    runtime_id = str(request.get("runtime_id") or "codex_cli").strip() or "codex_cli"
    from moonmind.provider_profiles.isolation_policy import derive_isolation_policy

    isolation = derive_isolation_policy(
        runtime_id=runtime_id,
        provider_id="openai",
        authentication_method="oauth",
        credential_source="oauth_volume",
        runtime_materialization_mode="oauth_home",
    )
    assert isolation is not None
    return {
        "profiles": [
            {
                "profile_id": "default-managed",
                "runtime_id": runtime_id,
                "provider_id": "openai",
                "credential_source": "oauth_volume",
                "runtime_materialization_mode": "oauth_home",
                "auth_state": "connected",
                "last_auth_method": "oauth",
                "clear_env_keys": list(isolation.keys),
                "auth_mode": "volume",
                "volume_ref": "test-volume",
                "volume_mount_path": "/tmp/auth",
                "account_label": "test-openai",
                "api_key_ref": None,
                "runtime_env_overrides": {},
                "api_key_env_var": None,
                "max_parallel_runs": 1,
                "cooldown_after_429_seconds": 900,
                "rate_limit_policy": "pause_and_retry",
                "max_lease_duration_seconds": 7200,
                "enabled": True,
            }
        ]
    }

@_activity.defn(name="provider_profile.ensure_manager")
async def mock_provider_profile_ensure_manager(
    request: dict[str, Any],
) -> dict[str, Any]:
    return {
        "started": True,
        "workflow_id": f"provider-profile-manager:{request.get('runtime_id', 'codex_cli')}",
    }

@_activity.defn(name="provider_profile.reset_manager")
async def mock_provider_profile_reset_manager(
    request: dict[str, Any],
) -> dict[str, Any]:
    return {
        "reset": True,
        "workflow_id": f"provider-profile-manager:{request.get('runtime_id', 'codex_cli')}",
    }


@_activity.defn(name="provider_profile.manager_state")
async def mock_provider_profile_manager_state(
    request: dict[str, Any]
) -> dict[str, Any]:
    return {
        "running": True,
        "workflow_id": f"provider-profile-manager:{request.get('runtime_id', 'codex_cli')}",
        "status": "RUNNING",
        "inspection_succeeded": True,
        "requester_pending": True,
    }


class FakeCodexSessionController:
    async def launch_session(self, request: Any) -> CodexManagedSessionHandle:
        return CodexManagedSessionHandle(
            sessionState={
                "sessionId": request.session_id,
                "sessionEpoch": request.session_epoch,
                "containerId": "ctr-test-codex",
                "threadId": "thread-test-codex",
            },
            status="ready",
            imageRef=str(request.image_ref),
        )

    async def send_turn(self, request: Any) -> CodexManagedSessionTurnResponse:
        return CodexManagedSessionTurnResponse(
            sessionState={
                "sessionId": request.session_id,
                "sessionEpoch": request.session_epoch,
                "containerId": request.container_id,
                "threadId": request.thread_id,
            },
            turnId="turn-test-codex",
            status="completed",
            metadata={
                "assistantText": "Recovered final answer without vendor turn id",
            },
        )

    async def fetch_session_summary(self, request: Any) -> CodexManagedSessionSummary:
        return CodexManagedSessionSummary(
            sessionState={
                "sessionId": request.session_id,
                "sessionEpoch": request.session_epoch,
                "containerId": request.container_id,
                "threadId": request.thread_id,
            },
            latestSummaryRef=None,
            latestCheckpointRef=None,
            latestControlEventRef=None,
            metadata={
                "lastAssistantText": "Recovered final answer without vendor turn id",
                "lastTurnId": "turn-test-codex",
                "lastTurnStatus": "completed",
                "lastTurnError": None,
            },
        )

    async def publish_session_artifacts(
        self,
        request: Any,
    ) -> CodexManagedSessionArtifactsPublication:
        return CodexManagedSessionArtifactsPublication(
            sessionState={
                "sessionId": request.session_id,
                "sessionEpoch": request.session_epoch,
                "containerId": request.container_id,
                "threadId": request.thread_id,
            },
            publishedArtifactRefs=(),
            latestSummaryRef=None,
            latestCheckpointRef=None,
            latestControlEventRef=None,
            metadata=dict(request.metadata),
        )

async def test_agent_run_managed_codex_session_recovers_terminal_rollout_without_turn_reference(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    managed_runtime_root = tmp_path / "agent_jobs"
    managed_run_root = managed_runtime_root / "managed_runs"
    monkeypatch.setattr(
        agent_run_module,
        "_MANAGED_RUNTIME_STORE_ROOT",
        str(managed_runtime_root),
    )
    rejected_store_calls = forbid_run_store_io_in_workflow_tasks(monkeypatch)
    run_store = ManagedRunStore(managed_run_root)
    runtime_activities = TemporalAgentRuntimeActivities(
        run_store=run_store,
        client_adapter=object(),
    )
    saved_run_records: list[dict[str, Any]] = []
    controller = FakeCodexSessionController()
    bridge_event_payloads: list[dict[str, Any]] = []

    @_activity.defn(name="agent_runtime.save_session_run_record")
    async def save_session_run_record(payload: dict[str, Any]) -> dict[str, Any]:
        saved_run_records.append(dict(payload))
        return await runtime_activities.agent_runtime_save_session_run_record(payload)

    @_activity.defn(name="agent_runtime.build_launch_context")
    async def build_launch_context(payload: dict[str, Any]) -> dict[str, Any]:
        profile = payload["profile"]
        return {
            "profile_id": profile["profile_id"],
            "credential_source": "volume",
            "delta_env_overrides": {},
            "passthrough_env_keys": [],
            "env_keys_count": 0,
        }

    @_activity.defn(name="agent_runtime.load_session_snapshot")
    async def load_session_snapshot(
        payload: dict[str, Any],
    ) -> CodexManagedSessionSnapshot:
        binding = CodexManagedSessionBinding.model_validate(payload)
        return CodexManagedSessionSnapshot(
            binding=binding,
            status="active",
            containerId=None,
            threadId=None,
            activeTurnId=None,
            terminationRequested=False,
        )

    @_activity.defn(name="agent_runtime.launch_session")
    async def launch_session(payload: dict[str, Any]) -> CodexManagedSessionHandle:
        request = LaunchCodexManagedSessionRequest.model_validate(payload["request"])
        return await controller.launch_session(
            type(
                "LaunchRequest",
                (),
                {
                    "session_id": request.session_id,
                    "session_epoch": request.session_epoch,
                    "image_ref": request.image_ref,
                },
            )()
        )

    @_activity.defn(name="agent_runtime.prepare_turn_instructions")
    async def prepare_turn_instructions(payload: dict[str, Any]) -> str:
        request = payload["request"]
        parameters = request.get("parameters") or {}
        return str(parameters.get("instructions") or "").strip() or "prepared instructions"

    @_activity.defn(name="agent_runtime.send_turn")
    async def send_turn(payload: dict[str, Any]) -> CodexManagedSessionTurnResponse:
        request = SendCodexManagedSessionTurnRequest.model_validate(payload)
        return await controller.send_turn(
            type(
                "SendTurnRequest",
                (),
                {
                    "session_id": request.session_id,
                    "session_epoch": request.session_epoch,
                    "container_id": request.container_id,
                    "thread_id": request.thread_id,
                },
            )()
        )

    @_activity.defn(name="agent_runtime.fetch_session_summary")
    async def fetch_session_summary(
        payload: dict[str, Any],
    ) -> CodexManagedSessionSummary:
        request = FetchCodexManagedSessionSummaryRequest.model_validate(payload)
        return await controller.fetch_session_summary(
            type(
                "SummaryRequest",
                (),
                {
                    "session_id": request.session_id,
                    "session_epoch": request.session_epoch,
                    "container_id": request.container_id,
                    "thread_id": request.thread_id,
                },
            )()
        )

    @_activity.defn(name="agent_runtime.publish_session_artifacts")
    async def publish_session_artifacts(
        payload: dict[str, Any],
    ) -> CodexManagedSessionArtifactsPublication:
        request = PublishCodexManagedSessionArtifactsRequest.model_validate(payload)
        return await controller.publish_session_artifacts(
            type(
                "PublishRequest",
                (),
                {
                    "session_id": request.session_id,
                    "session_epoch": request.session_epoch,
                    "container_id": request.container_id,
                    "thread_id": request.thread_id,
                    "metadata": dict(request.metadata),
                },
            )()
        )

    @_activity.defn(name="agent_runtime.publish_bridge_events")
    async def publish_bridge_events(payload: dict[str, Any]) -> dict[str, Any]:
        bridge_event_payloads.append(dict(payload))
        return {
            "bridgeSessionId": "brs-test-codex",
            "omnigentSessionId": payload["locator"]["sessionId"],
            "eventCount": 3,
        }

    @_activity.defn(name="agent_runtime.fetch_result")
    async def fetch_result(payload: dict[str, Any]) -> AgentRunResult:
        del payload
        return AgentRunResult(
            summary="Recovered final answer without vendor turn id",
            metadata={
                "sessionSummary": {
                    "metadata": {
                        "lastAssistantText": "Recovered final answer without vendor turn id",
                    }
                }
            },
        )

    request = AgentExecutionRequest(
        agentKind="managed",
        agentId="codex",
        executionProfileRef="default-managed",
        correlationId="corr-codex-rollout",
        idempotencyKey="idem-codex-rollout",
        parameters={
            "publishMode": "none",
            "instructions": "Shrink the dashboard title text a bit",
            "communication": {
                "mode": "omnigent_bridge",
                "compatibilityProfile": "moonmind.codex_direct_compat.v1",
            },
        },
        managedSession={
            "workflowId": "test-codex-session-workflow",
            "agentRunId": "agent-run-codex-rollout",
            "sessionId": "sess:test-codex-session-workflow",
            "sessionEpoch": 1,
            "runtimeId": "codex_cli",
            "executionProfileRef": "default-managed",
        },
    )

    original_patched = agent_run_module.workflow.patched
    legacy_history = None
    cutover_history = None

    async with await WorkflowEnvironment.start_time_skipping() as env:
        # This scenario advances through signals and immediate Activities, not
        # timers. Awaiting either AgentRun with automatic time skipping can
        # expire the still-live peer fixtures before their shutdown signals.
        with env.auto_time_skipping_disabled():
            async with Worker(
                env.client,
                task_queue="agent-run-task-queue",
                workflows=[
                    MoonMindAgentRun,
                    MockProviderProfileManager,
                    DummyCodexSessionWorkflow,
                ],
                workflow_runner=UnsandboxedWorkflowRunner(),
            ):
                async with Worker(
                    env.client,
                    task_queue=settings.temporal.activity_artifacts_task_queue,
                    activities=[
                        mock_provider_profile_list,
                        mock_provider_profile_ensure_manager,
                        mock_provider_profile_reset_manager,
                        mock_provider_profile_manager_state,
                    ],
                ):
                    async with Worker(
                        env.client,
                        task_queue=settings.temporal.activity_agent_runtime_task_queue,
                        activities=[
                            mock_publish_artifacts,
                            mock_cancel,
                            build_launch_context,
                            load_session_snapshot,
                            launch_session,
                            prepare_turn_instructions,
                            send_turn,
                            fetch_session_summary,
                            publish_session_artifacts,
                            publish_bridge_events,
                            save_session_run_record,
                            fetch_result,
                        ],
                    ):
                        manager_handle = await env.client.start_workflow(
                            MockProviderProfileManager.run,
                            {"runtime_id": "codex_cli"},
                            id="provider-profile-manager:codex_cli",
                            task_queue="agent-run-task-queue",
                        )
                        session_handle = await env.client.start_workflow(
                            DummyCodexSessionWorkflow.run,
                            request.managed_session.model_dump(mode="json", by_alias=True),
                            id=request.managed_session.workflow_id,
                            task_queue="agent-run-task-queue",
                        )

                        try:
                            # Record a real AgentRun history from before the bridge-events
                            # Activity patch. Replaying this history with current workflow
                            # code must not schedule the newly introduced Activity.
                            legacy_request = request.model_copy(deep=True)
                            legacy_request.correlation_id = "corr-codex-rollout-legacy"
                            legacy_request.idempotency_key = "idem-codex-rollout-legacy"

                            def patched_without_bridge_activity(patch_id: str) -> bool:
                                if patch_id in {
                                    agent_run_module.MANAGED_SESSION_BRIDGE_EVENTS_ACTIVITY_PATCH_ID,
                                    agent_run_module.MANAGED_SESSION_RUN_RECORD_ACTIVITY_PATCH_ID,
                                    agent_run_module.MANAGED_SESSION_TERMINAL_RUN_RECORD_ACTIVITY_PATCH_ID,
                                    "agent-run-supported-runtime-admission-v1",
                                }:
                                    return False
                                return original_patched(patch_id)

                            monkeypatch.setattr(
                                agent_run_module.workflow,
                                "patched",
                                patched_without_bridge_activity,
                            )
                            legacy_handle = await env.client.start_workflow(
                                MoonMindAgentRun.run,
                                legacy_request,
                                id="test-agent-run-managed-codex-rollout-pre-bridge-patch",
                                task_queue="agent-run-task-queue",
                            )
                            legacy_result = await asyncio.wait_for(legacy_handle.result(), timeout=30)
                            assert isinstance(legacy_result, AgentRunResult)
                            assert legacy_result.failure_class is None
                            legacy_history = await legacy_handle.fetch_history()
                            assert (await manager_handle.describe()).status == WorkflowExecutionStatus.RUNNING
                            assert (await session_handle.describe()).status == WorkflowExecutionStatus.RUNNING
                            assert bridge_event_payloads == []
                            # Histories from before the record Activity neither
                            # schedule it nor write the record from workflow code.
                            assert saved_run_records == []
                            assert run_store.load("agent-run-codex-rollout") is None

                            # A run already past its first record save when the
                            # save moved to an Activity still records its outcome.
                            cutover_request = request.model_copy(deep=True)
                            cutover_request.correlation_id = "corr-codex-rollout-cutover"
                            cutover_request.idempotency_key = "idem-codex-rollout-cutover"

                            def patched_mid_flight(patch_id: str) -> bool:
                                if (
                                    patch_id
                                    == agent_run_module.MANAGED_SESSION_TERMINAL_RUN_RECORD_ACTIVITY_PATCH_ID
                                ):
                                    return original_patched(patch_id)
                                return patched_without_bridge_activity(patch_id)

                            monkeypatch.setattr(
                                agent_run_module.workflow,
                                "patched",
                                patched_mid_flight,
                            )
                            cutover_handle = await env.client.start_workflow(
                                MoonMindAgentRun.run,
                                cutover_request,
                                id="test-agent-run-managed-codex-rollout-cutover",
                                task_queue="agent-run-task-queue",
                            )
                            cutover_result = await asyncio.wait_for(
                                cutover_handle.result(), timeout=30
                            )
                            assert cutover_result.failure_class is None
                            cutover_history = await cutover_handle.fetch_history()
                            assert [item["status"] for item in saved_run_records] == [
                                "completed"
                            ]
                            cutover_record = run_store.load("agent-run-codex-rollout")
                            assert cutover_record is not None
                            assert cutover_record.status == "completed"
                            assert cutover_record.workflow_id == (
                                "test-agent-run-managed-codex-rollout-cutover"
                            )
                            saved_run_records.clear()
                            monkeypatch.setattr(
                                agent_run_module.workflow,
                                "patched",
                                original_patched,
                            )

                            result = await asyncio.wait_for(
                                env.client.execute_workflow(
                                    MoonMindAgentRun.run,
                                    request,
                                    id="test-agent-run-managed-codex-rollout-recovery",
                                    task_queue="agent-run-task-queue",
                                ),
                                timeout=30,
                            )
                            assert (await manager_handle.describe()).status == WorkflowExecutionStatus.RUNNING
                            assert (await session_handle.describe()).status == WorkflowExecutionStatus.RUNNING
                        finally:
                            await asyncio.wait_for(
                                _shutdown_fixture_workflow(session_handle, DummyCodexSessionWorkflow.shutdown),
                                timeout=10,
                            )
                            await asyncio.wait_for(
                                _shutdown_fixture_workflow(manager_handle, MockProviderProfileManager.shutdown),
                                timeout=10,
                            )

                        assert isinstance(result, AgentRunResult)
                        assert result.failure_class is None
                        assert result.summary == "Recovered final answer without vendor turn id"
                        assert isinstance(result.metadata, dict)
                        assert result.metadata["sessionSummary"]["metadata"][
                            "lastAssistantText"
                        ] == "Recovered final answer without vendor turn id"
                        assert [item["phase"] for item in bridge_event_payloads] == [
                            "started", "terminal"
                        ]
                        bridge_payload = bridge_event_payloads[1]
                        assert bridge_payload["compatibilityProfile"] == (
                            "moonmind.codex_direct_compat.v1"
                        )
                        assert bridge_payload["producer"] == "direct_codex_managed_session"
                        assert bridge_payload["request"]["parameters"]["communication"][
                            "mode"
                        ] == "omnigent_bridge"
                        assert bridge_payload["locator"]["sessionId"] == (
                            "sess:test-codex-session-workflow"
                        )
                        assert bridge_payload["turnResponse"]["metadata"][
                            "assistantText"
                        ] == "Recovered final answer without vendor turn id"
                        assert [item["status"] for item in saved_run_records] == [
                            "running",
                            "completed",
                        ]
                        record = run_store.load("agent-run-codex-rollout")
                        assert record is not None
                        assert record.status == "completed"
                        assert record.workflow_id == (
                            "test-agent-run-managed-codex-rollout-recovery"
                        )
                        assert record.session_id == "sess:test-codex-session-workflow"
                        assert record.container_id == "ctr-test-codex"
                        assert record.thread_id == "thread-test-codex"
                        assert record.workspace_path == str(
                            managed_runtime_root.resolve()
                            / "agent-run-codex-rollout"
                            / "repo"
                        )
                        assert record.live_stream_capable is True
                        assert record.finished_at is not None

    assert legacy_history is not None
    replayer = Replayer(
        workflows=[MoonMindAgentRun],
        workflow_runner=UnsandboxedWorkflowRunner(),
    )
    await replayer.replay_workflow(legacy_history)
    await replayer.replay_workflow(cutover_history)
    assert rejected_store_calls == []


def test_agent_execution_request_rejects_top_level_communication_field() -> None:
    with pytest.raises(ValidationError):
        AgentExecutionRequest.model_validate(
            {
                "agentKind": "managed",
                "agentId": "codex",
                "correlationId": "corr-invalid-communication",
                "idempotencyKey": "idem-invalid-communication",
                "communication": {"mode": "omnigent_bridge"},
                "parameters": {
                    "instructions": "do work",
                },
            }
        )


@pytest.mark.parametrize("already_completed", [False, True])
async def test_fixture_cleanup_verifies_completed_signal_race(already_completed):
    handle = SimpleNamespace(
        signal=AsyncMock(),
        result=AsyncMock(return_value={}),
        describe=AsyncMock(
            return_value=SimpleNamespace(status=WorkflowExecutionStatus.COMPLETED)
        ),
    )
    if already_completed:
        handle.signal.side_effect = RPCError(
            "Completed workflow", RPCStatusCode.NOT_FOUND, b""
        )
    await _shutdown_fixture_workflow(handle, "shutdown")
    handle.signal.assert_awaited_once_with("shutdown")
    handle.result.assert_awaited_once_with()
    if already_completed:
        handle.describe.assert_awaited_once_with()
    else:
        handle.describe.assert_not_awaited()


@pytest.mark.parametrize(
    "code,status",
    [
        ("NOT_FOUND", "RUNNING"),
        ("NOT_FOUND", "FAILED"),
        ("NOT_FOUND", "CANCELED"),
        ("NOT_FOUND", "TERMINATED"),
        ("NOT_FOUND", "TIMED_OUT"),
        ("UNAVAILABLE", "COMPLETED"),
        ("PERMISSION_DENIED", "COMPLETED"),
    ],
)
async def test_fixture_cleanup_does_not_hide_rpc_or_terminal_failures(code, status):
    error = RPCError("fixture failure", RPCStatusCode[code], b"")
    handle = SimpleNamespace(
        signal=AsyncMock(side_effect=error),
        result=AsyncMock(),
        describe=AsyncMock(
            return_value=SimpleNamespace(status=WorkflowExecutionStatus[status])
        ),
    )
    with pytest.raises(RPCError) as raised:
        await _shutdown_fixture_workflow(handle, "shutdown")
    assert raised.value is error
    if code == "NOT_FOUND":
        assert f"Fixture shutdown refused: workflow status={status}" in error.__notes__
    if code == "NOT_FOUND" and status != "RUNNING":
        handle.result.assert_awaited_once_with()
    else:
        handle.result.assert_not_awaited()
    if code != "NOT_FOUND":
        handle.describe.assert_not_awaited()


async def test_fixture_cleanup_still_surfaces_unreadable_completion():
    handle = SimpleNamespace(
        signal=AsyncMock(
            side_effect=RPCError("Completed workflow", RPCStatusCode.NOT_FOUND, b"")
        ),
        describe=AsyncMock(
            return_value=SimpleNamespace(status=WorkflowExecutionStatus.COMPLETED)
        ),
        result=AsyncMock(side_effect=RuntimeError("unreadable completion")),
    )
    with pytest.raises(RuntimeError, match="unreadable completion"):
        await _shutdown_fixture_workflow(handle, "shutdown")


async def test_fixture_cleanup_does_not_hide_missing_execution():
    missing = RPCError("Unknown workflow", RPCStatusCode.NOT_FOUND, b"")
    handle = SimpleNamespace(
        signal=AsyncMock(
            side_effect=RPCError("not found", RPCStatusCode.NOT_FOUND, b"")
        ),
        describe=AsyncMock(side_effect=missing),
        result=AsyncMock(),
    )
    with pytest.raises(RPCError) as raised:
        await _shutdown_fixture_workflow(handle, "shutdown")
    assert raised.value is missing
    handle.result.assert_not_awaited()


async def test_fixture_cleanup_accepts_real_completed_execution():
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(
            env.client,
            task_queue="completed-fixture-cleanup",
            workflows=[DummyCodexSessionWorkflow],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                DummyCodexSessionWorkflow.run,
                {"fixture": "cleanup"},
                id="test-completed-fixture-cleanup",
                task_queue="completed-fixture-cleanup",
            )
            await _shutdown_fixture_workflow(handle, DummyCodexSessionWorkflow.shutdown)
            assert (await handle.describe()).status == WorkflowExecutionStatus.COMPLETED
            # A second shutdown targets the retained closed execution, not a new run.
            await _shutdown_fixture_workflow(handle, DummyCodexSessionWorkflow.shutdown)
            assert (await handle.result())["binding"] == {"fixture": "cleanup"}


async def test_mock_manager_tolerates_closed_requester():
    # AgentRun may re-request a slot and close before the manager answers.
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(
            env.client,
            task_queue="closed-requester-fixture",
            workflows=[MockProviderProfileManager, DummyCodexSessionWorkflow],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            requester = await env.client.start_workflow(
                DummyCodexSessionWorkflow.run,
                {"fixture": "closed-requester"},
                id="test-closed-slot-requester",
                task_queue="closed-requester-fixture",
            )
            await _shutdown_fixture_workflow(
                requester, DummyCodexSessionWorkflow.shutdown
            )
            manager = await env.client.start_workflow(
                MockProviderProfileManager.run,
                {"runtime_id": "codex_cli"},
                id="test-closed-requester-manager",
                task_queue="closed-requester-fixture",
            )
            await manager.signal(
                MockProviderProfileManager.request_slot,
                {"requester_workflow_id": requester.id},
            )
            await _shutdown_fixture_workflow(
                manager, MockProviderProfileManager.shutdown
            )


async def test_fixture_cleanup_preserves_terminal_failure_as_shutdown_cause():
    shutdown_error = RPCError("Completed workflow", RPCStatusCode.NOT_FOUND, b"")
    terminal_error = RuntimeError("fixture manager failure")
    handle = SimpleNamespace(
        signal=AsyncMock(side_effect=shutdown_error),
        describe=AsyncMock(
            return_value=SimpleNamespace(status=WorkflowExecutionStatus.FAILED)
        ),
        result=AsyncMock(side_effect=terminal_error),
    )
    with pytest.raises(RPCError) as raised:
        await _shutdown_fixture_workflow(handle, "shutdown")
    assert raised.value is shutdown_error
    assert raised.value.__cause__ is terminal_error
    assert "Fixture shutdown refused: workflow status=FAILED" in raised.value.__notes__
