import sys
import pytest
import asyncio
import json
from datetime import UTC, datetime, timedelta
from typing import Any

from temporalio import workflow
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, Worker, UnsandboxedWorkflowRunner
from temporalio.client import WorkflowFailureError
from moonmind.schemas.agent_runtime_models import (
    MANAGED_PROCESS_LOST_DURING_RECONCILIATION,
    AgentExecutionRequest,
    AgentRunResult,
    AgentRunStatus,
    ProfileSelector,
)
from moonmind.workflows.temporal.workflows.agent_run import (
    MANAGED_RUNTIME_PROFILE_TIER_POLICY_VERSION,
    MoonMindAgentRun,
    DEFAULT_ACTIVITY_CATALOG,
    _SLOT_WAIT_TIMEOUT_SECONDS,
)
from tests.support.temporal_guards import forbid_run_store_io_in_workflow_tasks

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.integration_ci]


@pytest.fixture(autouse=True)
def _register_test_agent_capabilities(monkeypatch):
    """Register the generic lifecycle fake without enabling an unknown product runtime."""
    from moonmind.workflows.executions.runtime_capabilities import (
        RUNTIME_EXECUTION_CAPABILITIES,
        resolve_runtime_execution_capabilities,
    )

    supported = resolve_runtime_execution_capabilities("claude_code")
    fake = supported.model_copy(
        update={
            "runtime_id": "test_agent",
            "agent_identity": supported.agent_identity.model_copy(
                update={"agent_id": "test_agent"}
            ),
        }
    )
    monkeypatch.setitem(RUNTIME_EXECUTION_CAPABILITIES._descriptors, "test_agent", fake)


# Local mock activities that simulate the catalog-routed activities
# (the standalone stubs were removed in favor of catalog routing).
from temporalio import activity as _activity


@_activity.defn(name="agent_runtime.publish_artifacts")
async def mock_publish_artifacts(
    result: AgentRunResult | None = None,
) -> AgentRunResult | None:
    return result


_managed_cancel_count = 0


def _request_get(request: object, *keys: str, default: Any = None) -> Any:
    if isinstance(request, dict):
        for key in keys:
            if key in request:
                return request[key]
        return default
    for key in keys:
        value = getattr(request, key, None)
        if value is not None:
            return value
    return default


@_activity.defn(name="agent_runtime.cancel")
async def mock_cancel(request: dict) -> AgentRunStatus:
    global _managed_cancel_count
    _managed_cancel_count += 1
    return AgentRunStatus(
        runId=_request_get(request, "run_id", "runId", default="unknown"),
        agentKind=_request_get(
            request,
            "agent_kind",
            "agentKind",
            default="unknown",
        ),
        agentId="managed",
        status="canceled",
    )


@_activity.defn(name="provider_profile.list")
async def mock_provider_profile_list(request: dict) -> dict:
    """Return managed profiles for exact-profile and selector routing tests."""
    runtime_id = request.get("runtime_id", "test_agent")
    from moonmind.provider_profiles.isolation_policy import derive_isolation_policy

    provider_id = "anthropic" if runtime_id == "claude_code" else "openai"
    isolation = derive_isolation_policy(
        runtime_id=runtime_id,
        provider_id=provider_id,
        authentication_method="oauth",
        credential_source="oauth_volume",
        runtime_materialization_mode="oauth_home",
    )
    profiles = [
        {
            "profile_id": "default-managed",
            "runtime_id": runtime_id,
            "provider_id": provider_id,
            "credential_source": "oauth_volume",
            "runtime_materialization_mode": "oauth_home",
            "auth_state": "connected",
            "last_auth_method": "oauth",
            "clear_env_keys": list(isolation.keys) if isolation is not None else [],
            "auth_mode": "volume",
            "volume_ref": "test-volume",
            "volume_mount_path": "/tmp/auth",
            "account_label": "test",
            "api_key_ref": None,
            "runtime_env_overrides": {},
            "api_key_env_var": None,
            "max_parallel_runs": 1,
            "cooldown_after_429_seconds": 900,
            "rate_limit_policy": "pause_and_retry",
            "max_lease_duration_seconds": 7200,
            "enabled": True,
        },
        {
            "profile_id": "explicit-openai-profile",
            "runtime_id": runtime_id,
            "provider_id": "openai",
            "auth_mode": "volume",
            "volume_ref": "test-volume",
            "volume_mount_path": "/tmp/auth",
            "account_label": "openai",
            "api_key_ref": None,
            "runtime_env_overrides": {},
            "api_key_env_var": None,
            "max_parallel_runs": 1,
            "cooldown_after_429_seconds": 900,
            "rate_limit_policy": "pause_and_retry",
            "max_lease_duration_seconds": 7200,
            "enabled": True,
        },
        {
            "profile_id": "alternate-managed",
            "runtime_id": runtime_id,
            "provider_id": provider_id,
            "auth_mode": "volume",
            "volume_ref": "test-volume",
            "volume_mount_path": "/tmp/auth",
            "account_label": "alternate",
            "api_key_ref": None,
            "runtime_env_overrides": {},
            "api_key_env_var": None,
            "max_parallel_runs": 1,
            "cooldown_after_429_seconds": 900,
            "rate_limit_policy": "pause_and_retry",
            "max_lease_duration_seconds": 7200,
            "enabled": True,
        },
    ]
    profiles.extend(
        dict(profiles[0], profile_id=profile_id)
        for profile_id in _extra_provider_profile_ids
    )
    if runtime_id == "claude_code":
        profiles.append(
            {
                "profile_id": "claude-managed",
                "runtime_id": runtime_id,
                "provider_id": "anthropic",
                "auth_mode": "volume",
                "volume_ref": "test-volume",
                "volume_mount_path": "/tmp/auth",
                "account_label": "claude",
                "api_key_ref": None,
                "runtime_env_overrides": {},
                "api_key_env_var": None,
                "max_parallel_runs": 1,
                "cooldown_after_429_seconds": 900,
                "rate_limit_policy": "pause_and_retry",
                "max_lease_duration_seconds": 7200,
                "enabled": True,
            }
        )
    if runtime_id == "codex_cli":
        profiles.append(
            {
                "profile_id": "codex-managed",
                "runtime_id": runtime_id,
                "provider_id": "openai",
                "auth_mode": "volume",
                "volume_ref": "test-volume",
                "volume_mount_path": "/tmp/auth",
                "account_label": "codex",
                "api_key_ref": None,
                "runtime_env_overrides": {},
                "api_key_env_var": None,
                "max_parallel_runs": 1,
                "cooldown_after_429_seconds": 900,
                "rate_limit_policy": "pause_and_retry",
                "max_lease_duration_seconds": 7200,
                "enabled": True,
            }
        )
    for profile in profiles:
        profile.setdefault("credential_source", "oauth_volume")
        profile.setdefault("runtime_materialization_mode", "oauth_home")
        profile.setdefault("auth_state", "connected")
        profile.setdefault("last_auth_method", "oauth")
        policy = derive_isolation_policy(
            runtime_id=runtime_id,
            provider_id=profile["provider_id"],
            authentication_method="oauth",
            credential_source="oauth_volume",
            runtime_materialization_mode="oauth_home",
        )
        if policy is not None:
            profile["clear_env_keys"] = list(policy.keys)
    return {"profiles": profiles}

@_activity.defn(name="provider_profile.ensure_manager")
async def mock_provider_profile_ensure_manager(request: dict) -> dict:
    global _provider_profile_ensure_manager_count
    _provider_profile_ensure_manager_count += 1
    return {"started": True, "workflow_id": f"provider-profile-manager:{request.get('runtime_id', 'test')}"}

@_activity.defn(name="provider_profile.reset_manager")
async def mock_provider_profile_reset_manager(request: dict) -> dict:
    global _provider_profile_reset_manager_count
    _provider_profile_reset_manager_count += 1
    return {"reset": True, "workflow_id": f"provider-profile-manager:{request.get('runtime_id', 'test')}"}


_extra_provider_profile_ids: list[str] = []
_provider_profile_ensure_manager_count = 0
_provider_profile_reset_manager_count = 0
_provider_profile_manager_state_count = 0
_provider_profile_manager_state_mode = "running"


@_activity.defn(name="provider_profile.manager_state")
async def mock_provider_profile_manager_state(request: dict) -> dict:
    global _provider_profile_manager_state_count
    _provider_profile_manager_state_count += 1
    workflow_id = f"provider-profile-manager:{request.get('runtime_id', 'test')}"
    if _provider_profile_manager_state_mode == "ambiguous":
        return {
            "running": True,
            "workflow_id": workflow_id,
            "status": "RUNNING",
            "inspection_succeeded": False,
            "inspection_status": "QUERY_TIMEOUT",
        }
    if _provider_profile_manager_state_mode == "stopped":
        return {"running": False, "workflow_id": workflow_id, "status": "COMPLETED"}
    if _provider_profile_manager_state_mode == "idle":
        return {
            "running": True,
            "workflow_id": workflow_id,
            "status": "RUNNING",
            "inspection_succeeded": True,
            "requester_pending": False,
        }
    return {
        "running": True,
        "workflow_id": workflow_id,
        "status": "RUNNING",
        "inspection_succeeded": True,
        "requester_pending": True,
    }


# Collect all activities that need to be registered on the main task queue.
_COMMON_AGENT_RUN_ACTIVITIES = [
    mock_publish_artifacts,
    mock_cancel,
    mock_provider_profile_list,
    mock_provider_profile_ensure_manager,
    mock_provider_profile_reset_manager,
    mock_provider_profile_manager_state,
]

_managed_launch_requests: list[dict] = []
_managed_status_mode = "default"
_managed_status_poll_count = 0
_managed_fetch_result_count = 0


@_activity.defn(name="agent_runtime.launch")
async def mock_agent_runtime_launch(request: dict) -> dict:
    """Simulate launching a managed agent container."""
    _managed_launch_requests.append(dict(request))
    return {
        "container_id": "test-container-001",
        "status": "running",
        "agent_id": request.get("agent_id", "test_agent"),
    }


@_activity.defn(name="agent_runtime.build_launch_context")
async def mock_agent_runtime_build_launch_context(request: dict) -> dict:
    profile = request["profile"]
    return {
        "profile_id": profile["profile_id"],
        "credential_source": "volume",
        "delta_env_overrides": {},
        "passthrough_env_keys": [],
        "env_keys_count": 0,
    }


@_activity.defn(name="agent_runtime.status")
async def mock_agent_runtime_status(request: dict) -> dict:
    """Simulate polling the agent's execution status."""
    global _managed_status_poll_count
    _managed_status_poll_count += 1
    if _managed_status_mode == "silent_then_completed":
        status = "completed" if _managed_status_poll_count >= 3 else "running"
        metadata: dict[str, Any] = {"runtimeId": "claude_code"}
        if status == "completed":
            metadata["finishedAt"] = datetime.now(tz=UTC).isoformat()
            metadata["exitCode"] = 0
        return {
            "runId": request.get("runId")
            or request.get("run_id")
            or "test-managed-run",
            "agentKind": "managed",
            "agentId": request.get("agentId")
            or request.get("agent_id")
            or "claude_code",
            "status": status,
            "metadata": metadata,
        }
    if _managed_status_mode == "silent_then_rate_limited_after_cancel":
        if not _managed_cancel_count:
            status = "running"
        elif _managed_fetch_result_count == 0:
            status = "canceled"
        else:
            status = "failed"
        metadata = {"runtimeId": "claude_code"}
        if status in {"canceled", "failed"}:
            metadata["finishedAt"] = datetime.now(tz=UTC).isoformat()
            metadata["exitCode"] = -9
        return {
            "runId": request.get("runId")
            or request.get("run_id")
            or "test-managed-run",
            "agentKind": "managed",
            "agentId": request.get("agentId")
            or request.get("agent_id")
            or "claude_code",
            "status": status,
            "metadata": metadata,
        }
    if _managed_status_mode == "process_lost_then_completed":
        status = "failed" if len(_managed_launch_requests) == 1 else "completed"
        return {
            "runId": request.get("runId")
            or request.get("run_id")
            or "test-managed-run",
            "agentKind": "managed",
            "agentId": request.get("agentId")
            or request.get("agent_id")
            or "claude_code",
            "status": status,
            "metadata": {
                "runtimeId": "claude_code",
                "finishedAt": datetime.now(tz=UTC).isoformat(),
                "exitCode": 0 if status == "completed" else None,
            },
        }
    return {
        "status": "running",
        "container_id": request.get("container_id", "test-container-001"),
    }

@_activity.defn(name="agent_runtime.fetch_result")
async def mock_agent_runtime_fetch_result(request: dict) -> dict:
    """Simulate fetching the agent's final result."""
    global _managed_fetch_result_count
    _managed_fetch_result_count += 1
    if _managed_status_mode == "silent_then_completed":
        return {
            "summary": "Managed run completed during no-progress grace.",
            "metadata": {
                "normalizedStatus": "completed",
                "fetchRunId": request.get("runId") or request.get("run_id"),
            },
        }
    if _managed_status_mode == "silent_then_rate_limited_after_cancel":
        if _managed_fetch_result_count == 1:
            return {
                "summary": "Managed run canceled before provider classification.",
                "failureClass": "execution_error",
                "metadata": {
                    "normalizedStatus": "canceled",
                    "fetchRunId": request.get("runId") or request.get("run_id"),
                },
            }
        return {
            "summary": "Provider rate limit reached; retry after cooldown.",
            "failureClass": "integration_error",
            "providerErrorCode": "429",
            "retryRecommendation": "retry_after_cooldown",
            "metadata": {
                "normalizedStatus": "failed",
                "fetchRunId": request.get("runId") or request.get("run_id"),
                "providerFailure": {
                    "providerErrorClass": "rate_limit",
                    "providerErrorCode": "429",
                    "retryRecommendation": "retry_after_cooldown",
                    "sanitizedSummary": (
                        "Provider rate limit reached; the run will retry "
                        "after a profile cooldown."
                    ),
                },
            },
        }
    if _managed_status_mode == "process_lost_then_completed":
        if _managed_fetch_result_count == 1:
            return {
                "summary": "Managed worker restarted while the process was running.",
                "failureClass": "system_error",
                "providerErrorCode": (
                    MANAGED_PROCESS_LOST_DURING_RECONCILIATION
                ),
                "metadata": {
                    "normalizedStatus": "failed",
                    "fetchRunId": request.get("runId")
                    or request.get("run_id"),
                },
            }
        return {
            "summary": "Replacement process recovered the durable workspace.",
            "metadata": {
                "normalizedStatus": "completed",
                "fetchRunId": request.get("runId")
                or request.get("run_id"),
            },
        }
    return {
        "summary": "Completed via test mock",
        "artifacts": [],
    }

# Add launch/status/fetch_result to the common activities list
_COMMON_AGENT_RUN_ACTIVITIES.extend([
    mock_agent_runtime_launch,
    mock_agent_runtime_build_launch_context,
    mock_agent_runtime_status,
    mock_agent_runtime_fetch_result,
])

@workflow.defn(name="MoonMind.ProviderProfileManager")
class MockProviderProfileManager:
    def __init__(self):
        self._shutdown = False
        self.pending_requests = []
        self._leases: dict[str, str] = {}  # profile_id -> workflow_id
        self.cooldown_reports: list[dict] = []
        self.cooldowns: dict[str, str] = {}
        self.default_profile_id = "default-managed"
        self.selector_provider_map: dict[str, str] = {}
        self.resolved_profiles: list[str] = []

    @workflow.signal
    def request_slot(self, payload: dict) -> None:
        profile_id = payload.get("execution_profile_ref") or payload.get("profile_id")
        if not profile_id:
            profile_selector = payload.get("profile_selector") or {}
            provider_id = profile_selector.get("providerId")
            profile_id = self.selector_provider_map.get(provider_id)
        if profile_id:
            self.resolved_profiles.append(profile_id)
        self.pending_requests.append(payload)

    @workflow.signal
    def release_slot(self, payload: dict) -> None:
        """Release a slot lease. Removes the lease if the workflow_id matches."""
        requester_id = payload.get("requester_workflow_id")
        # Find and remove any lease held by this requester
        to_remove = [p for p, wf in self._leases.items() if wf == requester_id]
        for p in to_remove:
            del self._leases[p]

    @workflow.signal
    def report_cooldown(self, payload: dict) -> None:
        self.cooldown_reports.append(dict(payload))
        profile_id = payload.get("profile_id", "default-managed")
        cooldown_seconds = int(payload.get("cooldown_seconds", 0))
        self.cooldowns[profile_id] = (
            workflow.now() + timedelta(seconds=cooldown_seconds)
        ).isoformat()

    @workflow.signal
    def sync_profiles(self, payload: dict) -> None:
        """Accept a profiles sync signal (no-op in test)."""
        pass

    @workflow.query
    def get_state(self) -> dict:
        return {
            "leases": dict(self._leases),
            "pending_requests": self.pending_requests,
            "cooldown_reports": list(self.cooldown_reports),
            "cooldowns": dict(self.cooldowns),
            "resolved_profiles": list(self.resolved_profiles),
        }

    @workflow.run
    async def run(self, input_payload: dict) -> dict:
        assign_slots = input_payload.get("assign_slots", True)
        self.default_profile_id = input_payload.get(
            "default_profile_id", self.default_profile_id
        )
        self.selector_provider_map = dict(input_payload.get("selector_provider_map") or {})
        while not self._shutdown:
            await workflow.wait_condition(lambda: len(self.pending_requests) > 0 or self._shutdown)
            if self._shutdown:
                break
            while self.pending_requests:
                req = self.pending_requests.pop(0)
                if assign_slots:
                    profile_id = (
                        req.get("execution_profile_ref")
                        or req.get("profile_id")
                        or self.selector_provider_map.get(
                            (req.get("profile_selector") or {}).get("providerId")
                        )
                        or self.default_profile_id
                    )
                    cooldown_until = self.cooldowns.get(profile_id)
                    if cooldown_until is not None:
                        cooldown_dt = datetime.fromisoformat(cooldown_until)
                        if workflow.now() < cooldown_dt:
                            self.pending_requests.insert(0, req)
                            await workflow.sleep(
                                (cooldown_dt - workflow.now()).total_seconds()
                            )
                            continue
                    self._leases[profile_id] = req["requester_workflow_id"]
                    handle = workflow.get_external_workflow_handle(req["requester_workflow_id"])
                    await handle.signal("slot_assigned", {"profile_id": profile_id})
        return {}

@workflow.defn(name="TestAgentRunParent")
class TestAgentRunParent:
    def __init__(self) -> None:
        self.state_changes: list[dict[str, str]] = []
        self.profile_assignments: list[dict] = []

    @workflow.signal
    def child_state_changed(self, new_state: str, reason: str) -> None:
        self.state_changes.append({"state": new_state, "reason": reason})

    @workflow.signal
    def agent_run_progress(self, payload: dict) -> None:
        # Current histories use the typed progress projection; retain assertions
        # on the parent-visible state and explanation across both transports.
        self.state_changes.append(
            {"state": payload["state"], "reason": payload.get("summary", "")}
        )

    @workflow.signal
    def profile_assigned(self, payload: dict) -> None:
        self.profile_assignments.append(dict(payload))

    @workflow.query
    def get_state(self) -> dict:
        return {
            "state_changes": list(self.state_changes),
            "profile_assignments": list(self.profile_assignments),
        }

    @workflow.run
    async def run(self, request: AgentExecutionRequest) -> AgentRunResult:
        return await workflow.execute_child_workflow(
            MoonMindAgentRun.run,
            request,
            id=f"{workflow.info().workflow_id}:child",
            task_queue="agent-run-task-queue",
        )

@workflow.defn(name="MoonMind.ProviderProfileManager")
class RuntimeUpdateProviderProfileManager:
    def __init__(self) -> None:
        self.pending_requests: list[dict] = []
        self.assignable_profile_id = "alternate-managed"
        self.release_payloads: list[dict] = []
        self.request_payloads: list[dict] = []
        self.assign_then_update_model: str | None = None

    @workflow.signal
    def request_slot(self, payload: dict) -> None:
        requester = payload["requester_workflow_id"]
        self.request_payloads.append(dict(payload))
        self.pending_requests = [
            req
            for req in self.pending_requests
            if req.get("requester_workflow_id") != requester
        ]
        self.pending_requests.append(dict(payload))

    @workflow.signal
    def release_slot(self, payload: dict) -> None:
        self.release_payloads.append(dict(payload))
        requester = payload.get("requester_workflow_id")
        self.pending_requests = [
            req
            for req in self.pending_requests
            if req.get("requester_workflow_id") != requester
        ]

    @workflow.signal
    def report_cooldown(self, payload: dict) -> None:
        return None

    @workflow.signal
    def sync_profiles(self, payload: dict) -> None:
        return None

    @workflow.query
    def get_state(self) -> dict:
        return {
            "pending_requests": list(self.pending_requests),
            "release_payloads": list(self.release_payloads),
            "request_payloads": list(self.request_payloads),
            "assignable_profile_id": self.assignable_profile_id,
        }

    @workflow.run
    async def run(self, input_payload: dict) -> dict:
        self.assign_then_update_model = input_payload.get("assign_then_update_model")
        self.assignable_profile_id = input_payload.get(
            "assignable_profile_id",
            self.assignable_profile_id,
        )
        while True:
            await workflow.wait_condition(lambda: bool(self.pending_requests))
            req = self.pending_requests[0]
            if self.assign_then_update_model:
                self.pending_requests.pop(0)
                profile_id = req.get("execution_profile_ref") or "default-managed"
                handle = workflow.get_external_workflow_handle(
                    req["requester_workflow_id"]
                )
                await handle.signal(
                    "update_runtime_selection",
                    {"model": self.assign_then_update_model},
                )
                await handle.signal("slot_assigned", {"profile_id": profile_id})
                await workflow.sleep(3600)
                continue
            if (
                self.assignable_profile_id != "*"
                and req.get("execution_profile_ref") != self.assignable_profile_id
            ):
                await workflow.sleep(1)
                continue
            self.pending_requests.pop(0)
            handle = workflow.get_external_workflow_handle(req["requester_workflow_id"])
            assigned_profile_id = req.get("execution_profile_ref") or (
                "default-managed"
                if self.assignable_profile_id == "*"
                else self.assignable_profile_id
            )
            await handle.signal(
                "slot_assigned",
                {"profile_id": assigned_profile_id},
            )
            await workflow.sleep(3600)


@_activity.defn(name="agent_runtime.status")
async def mock_agent_runtime_status_rate_limited(request: dict) -> dict:
    return {
        "runId": request.get("run_id", "managed-rate-limit-run"),
        "agentKind": "managed",
        "agentId": request.get("agent_id", "claude_code"),
        "status": "failed",
    }


@_activity.defn(name="agent_runtime.fetch_result")
async def mock_agent_runtime_fetch_result_rate_limited(request: dict) -> dict:
    return {
        "summary": "Gemini API rate limit exceeded",
        "failureClass": "integration_error",
        "providerErrorCode": "429",
    }


@pytest.mark.asyncio
async def test_agent_run_workflow():
    _managed_launch_requests.clear()
    async with await WorkflowEnvironment.start_time_skipping() as env:
        # Main agent-run worker.
        async with (
            Worker(
                env.client,
                task_queue="agent-run-task-queue",
                workflows=[MoonMindAgentRun, MockProviderProfileManager],
                activities=_COMMON_AGENT_RUN_ACTIVITIES,
                workflow_runner=UnsandboxedWorkflowRunner(),
            ),
            Worker(
                env.client,
                task_queue=DEFAULT_ACTIVITY_CATALOG.resolve_activity(
                    "provider_profile.list"
                ).task_queue,
                activities=_COMMON_AGENT_RUN_ACTIVITIES,
            ),
            Worker(
                env.client,
                task_queue=DEFAULT_ACTIVITY_CATALOG.resolve_activity(
                    "agent_runtime.launch"
                ).task_queue,
                activities=_COMMON_AGENT_RUN_ACTIVITIES,
            ),
            Worker(
                env.client,
                task_queue=DEFAULT_ACTIVITY_CATALOG.resolve_activity(
                    "agent_runtime.cancel"
                ).task_queue,
                activities=[mock_cancel],
            ),
        ):
            request = AgentExecutionRequest(
                agent_kind="managed",
                agent_id="claude_code",
                execution_profile_ref="default-managed",
                correlation_id="corr-1",
                idempotency_key="idem-1",
            )

            # Start dummy manager
            runtime_mapping = {
                "claude_code": "claude_code",
                "claude": "claude_code",
                "codex": "codex_cli",
            }
            runtime_id = runtime_mapping.get(request.agent_id, request.agent_id)
            manager_id = f"provider-profile-manager:{runtime_id}"
            await env.client.start_workflow(
                MockProviderProfileManager.run,
                {"runtime_id": request.agent_id},
                id=manager_id,
                task_queue="agent-run-task-queue",
            )

            # Start workflow
            handle = await env.client.start_workflow(
                MoonMindAgentRun.run,
                request,
                id="test-workflow-1",
                task_queue="agent-run-task-queue",
            )

            # Signal completion
            result_payload = {"summary": "Success"}
            await handle.signal(MoonMindAgentRun.completion_signal, result_payload)

            result = await asyncio.wait_for(handle.result(), timeout=15)

            assert isinstance(result, AgentRunResult)
            assert result.summary == "Success"


@pytest.mark.parametrize("cancel_boundary", ["slot_wait", "profile_list", "manager_state"])
async def test_agent_run_workflow_cancellation(cancel_boundary):
    _managed_launch_requests.clear()
    admission_entered = asyncio.Event()
    activities = list(_COMMON_AGENT_RUN_ACTIVITIES)
    if cancel_boundary != "slot_wait":
        blocked_activity = {
            "profile_list": ("provider_profile.list", mock_provider_profile_list),
            "manager_state": ("provider_profile.manager_state", mock_provider_profile_manager_state),
        }[cancel_boundary]

        @_activity.defn(name=blocked_activity[0])
        async def hold_admission(request: dict) -> dict:
            # Keep a real admission activity in flight until cancellation. The
            # heartbeat lets the worker observe its server-side cancellation.
            admission_entered.set()
            while True:
                _activity.heartbeat()
                await asyncio.sleep(0.01)

        activities = [
            hold_admission if item is blocked_activity[1] else item
            for item in activities
        ]
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with (
            Worker(
                env.client,
                task_queue="agent-run-task-queue",
                workflows=[MoonMindAgentRun, MockProviderProfileManager],
                activities=activities,
                workflow_runner=UnsandboxedWorkflowRunner(),
            ),
            Worker(
                env.client,
                task_queue=DEFAULT_ACTIVITY_CATALOG.resolve_activity(
                    "provider_profile.list"
                ).task_queue,
                activities=activities,
            ),
            Worker(
                env.client,
                task_queue=DEFAULT_ACTIVITY_CATALOG.resolve_activity(
                    "agent_runtime.launch"
                ).task_queue,
                activities=activities,
            ),
            Worker(
                env.client,
                task_queue=DEFAULT_ACTIVITY_CATALOG.resolve_activity(
                    "agent_runtime.cancel"
                ).task_queue,
                activities=[mock_cancel],
            ),
        ):
            request = AgentExecutionRequest(
                agent_kind="managed",
                agent_id="claude_code",
                execution_profile_ref="default-managed",
                correlation_id="corr-1",
                idempotency_key="idem-1",
            )

            # Start dummy manager
            runtime_mapping = {
                "claude_code": "claude_code",
                "claude": "claude_code",
                "codex": "codex_cli",
            }
            runtime_id = runtime_mapping.get(request.agent_id, request.agent_id)
            manager_id = f"provider-profile-manager:{runtime_id}"
            await env.client.start_workflow(
                MockProviderProfileManager.run,
                {"runtime_id": request.agent_id, "assign_slots": False},
                id=manager_id,
                task_queue="agent-run-task-queue",
            )

            handle = await env.client.start_workflow(
                MoonMindAgentRun.run,
                request,
                id="test-workflow-cancel",
                task_queue="agent-run-task-queue",
            )

            if cancel_boundary == "slot_wait":
                # start_workflow only acknowledges startup, not admission. Wait for
                # the durable slot-wait timer so this tests cancellation while queued,
                # rather than racing profile discovery/manager inspection activities.
                async with asyncio.timeout(15):
                    while True:
                        history = await handle.fetch_history()
                        if any(
                            event.HasField("timer_started_event_attributes")
                            and event.timer_started_event_attributes.start_to_fire_timeout.ToTimedelta()
                            == timedelta(seconds=_SLOT_WAIT_TIMEOUT_SECONDS)
                            for event in history.events
                        ):
                            break
                        await asyncio.sleep(0.01)
            else:
                await asyncio.wait_for(admission_entered.wait(), timeout=15)
            assert not _managed_launch_requests
            await handle.cancel()

            with pytest.raises(WorkflowFailureError) as exc_info:
                await asyncio.wait_for(handle.result(), timeout=15)

            # Verifies that workflow was cancelled. Check the full exception chain
            # since the top-level message may be generic.
            exc_str = str(exc_info.value).lower()
            cause_str = (
                str(exc_info.value.__cause__).lower()
                if exc_info.value.__cause__
                else ""
            )
            assert (
                "cancel" in exc_str
                or "cancel" in cause_str
                or isinstance(exc_info.value.__cause__, asyncio.CancelledError)
            )
            assert not _managed_launch_requests
            history = await handle.fetch_history()
            await Replayer(
                workflows=[MoonMindAgentRun],
                workflow_runner=UnsandboxedWorkflowRunner(),
            ).replay_workflow(history)


async def test_slot_wait_preserves_durable_request_when_manager_inspection_is_ambiguous():
    """A busy manager query must not trigger ensure/re-request amplification."""
    global _provider_profile_ensure_manager_count
    global _provider_profile_manager_state_count
    global _provider_profile_manager_state_mode

    _provider_profile_ensure_manager_count = 0
    _provider_profile_manager_state_count = 0
    _provider_profile_manager_state_mode = "ambiguous"
    history = None
    try:
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with (
                Worker(
                    env.client,
                    task_queue="agent-run-task-queue-ambiguous-manager",
                    workflows=[
                        MoonMindAgentRun,
                        RuntimeUpdateProviderProfileManager,
                    ],
                    workflow_runner=UnsandboxedWorkflowRunner(),
                ),
                Worker(
                    env.client,
                    task_queue="mm.activity.artifacts",
                    activities=[
                        mock_provider_profile_list,
                        mock_provider_profile_ensure_manager,
                        mock_provider_profile_reset_manager,
                        mock_provider_profile_manager_state,
                    ],
                ),
            ):
                manager_id = "provider-profile-manager:codex_cli"
                await env.client.start_workflow(
                    RuntimeUpdateProviderProfileManager.run,
                    {
                        "runtime_id": "codex_cli",
                        "assignable_profile_id": "never-assign",
                    },
                    id=manager_id,
                    task_queue="agent-run-task-queue-ambiguous-manager",
                )
                manager_handle = env.client.get_workflow_handle(manager_id)
                child_handle = await env.client.start_workflow(
                    MoonMindAgentRun.run,
                    AgentExecutionRequest(
                        agent_kind="managed",
                        agent_id="codex_cli",
                        execution_profile_ref="default-managed",
                        correlation_id="ambiguous-manager:corr",
                        idempotency_key="ambiguous-manager:idem",
                    ),
                    id="test-agent-run-ambiguous-manager",
                    task_queue="agent-run-task-queue-ambiguous-manager",
                )

                manager_state = {}
                for _ in range(40):
                    manager_state = await manager_handle.query(
                        RuntimeUpdateProviderProfileManager.get_state
                    )
                    if (
                        manager_state.get("request_payloads")
                        and _provider_profile_manager_state_count >= 1
                    ):
                        break
                    await asyncio.sleep(0.05)

                assert len(manager_state.get("request_payloads", [])) == 1
                await env.sleep(_SLOT_WAIT_TIMEOUT_SECONDS + 5)

                for _ in range(40):
                    if _provider_profile_manager_state_count >= 2:
                        break
                    await asyncio.sleep(0.05)

                manager_state = await manager_handle.query(
                    RuntimeUpdateProviderProfileManager.get_state
                )
                assert _provider_profile_manager_state_count >= 2
                assert _provider_profile_ensure_manager_count == 0
                assert len(manager_state["request_payloads"]) == 1

                await child_handle.cancel()
                with pytest.raises(WorkflowFailureError):
                    await child_handle.result()
                history = await child_handle.fetch_history()

        assert history is not None
        await Replayer(
            workflows=[MoonMindAgentRun],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ).replay_workflow(history)
    finally:
        _provider_profile_manager_state_mode = "running"


async def test_provider_wait_entered_at_is_identical_on_replay(monkeypatch):
    """Replay reproduces the wait-entry time the parent saw on first execution.

    A worker restart during a long slot wait replays the AgentRun history; the
    ``wait_entered_at`` fragment must come from workflow time, not the
    replaying worker's wall clock.
    """
    observed: list[str] = []
    original_signal = MoonMindAgentRun._signal_parent_child_state_changed

    async def recording_signal(self, parent_info, new_state, reason):
        if new_state == "awaiting_slot" and "wait_entered_at=" in reason:
            observed.append(
                reason.split("wait_entered_at=", 1)[1].split(";", 1)[0].strip()
            )
        await original_signal(self, parent_info, new_state, reason)

    monkeypatch.setattr(
        MoonMindAgentRun, "_signal_parent_child_state_changed", recording_signal
    )
    task_queue = "agent-run-task-queue-wait-entered-replay"
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with (
            Worker(
                env.client,
                task_queue=task_queue,
                workflows=[MoonMindAgentRun, RuntimeUpdateProviderProfileManager],
                workflow_runner=UnsandboxedWorkflowRunner(),
            ),
            Worker(
                env.client,
                task_queue="mm.activity.artifacts",
                activities=[
                    mock_provider_profile_list,
                    mock_provider_profile_ensure_manager,
                    mock_provider_profile_reset_manager,
                    mock_provider_profile_manager_state,
                ],
            ),
        ):
            await env.client.start_workflow(
                RuntimeUpdateProviderProfileManager.run,
                {"runtime_id": "codex_cli", "assignable_profile_id": "never-assign"},
                id="provider-profile-manager:codex_cli",
                task_queue=task_queue,
            )
            handle = await env.client.start_workflow(
                MoonMindAgentRun.run,
                AgentExecutionRequest(
                    agent_kind="managed",
                    agent_id="codex_cli",
                    execution_profile_ref="default-managed",
                    correlation_id="wait-entered-replay:corr",
                    idempotency_key="wait-entered-replay:idem",
                ),
                id="test-agent-run-wait-entered-replay",
                task_queue=task_queue,
            )
            for _ in range(100):
                if observed:
                    break
                await asyncio.sleep(0.05)
            assert observed, "AgentRun never reported entering the provider wait"
            first_execution = observed[0]

            await handle.cancel()
            with pytest.raises(WorkflowFailureError):
                await handle.result()
            history = await handle.fetch_history()

    observed.clear()
    await Replayer(
        workflows=[MoonMindAgentRun],
        workflow_runner=UnsandboxedWorkflowRunner(),
    ).replay_workflow(history)

    assert observed, "replay did not reach the provider wait"
    assert observed[0] == first_execution


_ADMISSION_TASK_QUEUE = "agent-run-task-queue-admission"
_ADMISSION_SIGNALS = {
    "workflow_execution_signaled_event_attributes": {
        "Pause": "pause",
        "Resume": "resume",
        "slot_assigned": "slot_assigned",
    },
    "signal_external_workflow_execution_initiated_event_attributes": {
        "sync_profiles": "sync_profiles",
        "request_slot": "request_slot",
        "release_slot": "release_slot",
    },
}


def _admission_effects(history, labels: set[str]) -> list[str]:
    """Project an AgentRun history onto its admission and launch effects in order."""

    effects: list[str] = []
    for event in history.events:
        for field, names in _ADMISSION_SIGNALS.items():
            if event.HasField(field):
                effects.append(names.get(getattr(event, field).signal_name, ""))
        if (
            event.HasField("activity_task_scheduled_event_attributes")
            and event.activity_task_scheduled_event_attributes.activity_type.name
            == "agent_runtime.launch"
        ):
            effects.append("launch")
    return [effect for effect in effects if effect in labels]


async def _start_admission_workers(
    stack, env, *, manager, activities=_COMMON_AGENT_RUN_ACTIVITIES
) -> None:
    await stack.enter_async_context(
        Worker(
            env.client,
            task_queue=_ADMISSION_TASK_QUEUE,
            workflows=[MoonMindAgentRun, manager],
            workflow_runner=UnsandboxedWorkflowRunner(),
        )
    )
    activity_queues = {
        DEFAULT_ACTIVITY_CATALOG.resolve_activity(name).task_queue
        for name in (
            "provider_profile.list",
            "agent_runtime.launch",
            "agent_runtime.cancel",
        )
    }
    for task_queue in sorted(activity_queues):
        await stack.enter_async_context(
            Worker(env.client, task_queue=task_queue, activities=activities)
        )


async def _start_admission_manager(env, manager, payload: dict):
    return await env.client.start_workflow(
        manager.run,
        {"runtime_id": "claude_code", **payload},
        id="provider-profile-manager:claude_code",
        task_queue=_ADMISSION_TASK_QUEUE,
    )


def _admission_request(name: str, **overrides) -> AgentExecutionRequest:
    return AgentExecutionRequest(
        agent_kind="managed",
        agent_id="claude_code",
        execution_profile_ref="default-managed",
        correlation_id=f"{name}:corr",
        idempotency_key=f"{name}:idem",
        **overrides,
    )


async def _wait_for_managed_launch() -> None:
    for _ in range(100):
        if _managed_launch_requests:
            return
        await asyncio.sleep(0.1)
    raise AssertionError("managed launch activity was not invoked")


async def _wait_for_manager_requests(manager_handle, count: int) -> dict:
    for _ in range(100):
        state = await manager_handle.query("get_state")
        requests = state.get("request_payloads", state.get("resolved_profiles"))
        if len(requests) >= count:
            return state
        await asyncio.sleep(0.05)
    raise AssertionError(f"manager did not receive {count} slot request(s): {state}")


async def _complete_managed_run(handle) -> AgentRunResult:
    await handle.signal(MoonMindAgentRun.completion_signal, {"summary": "Success"})
    result = await asyncio.wait_for(handle.result(), timeout=15)
    assert result.summary == "Success"
    return result


async def _replay_agent_run(history) -> None:
    await Replayer(
        workflows=[MoonMindAgentRun],
        workflow_runner=UnsandboxedWorkflowRunner(),
    ).replay_workflow(history)


def _reset_admission_counters() -> None:
    global _provider_profile_ensure_manager_count
    global _provider_profile_reset_manager_count
    global _provider_profile_manager_state_count
    _managed_launch_requests.clear()
    _extra_provider_profile_ids.clear()
    _provider_profile_ensure_manager_count = 0
    _provider_profile_reset_manager_count = 0
    _provider_profile_manager_state_count = 0


async def test_agent_run_paused_before_admission_requests_no_slot_until_resumed():
    """A run paused before admission neither requests capacity nor launches."""
    from contextlib import AsyncExitStack

    _reset_admission_counters()
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with AsyncExitStack() as stack:
            await _start_admission_workers(
                stack, env, manager=MockProviderProfileManager
            )
            manager_handle = await _start_admission_manager(
                env, MockProviderProfileManager, {"assign_slots": True}
            )
            handle = await env.client.start_workflow(
                MoonMindAgentRun.run,
                _admission_request("pause-before-slot"),
                id="test-agent-run-paused-before-slot",
                task_queue=_ADMISSION_TASK_QUEUE,
                start_signal="Pause",
            )

            # Far longer than admission takes: an ungated run would have asked
            # the manager for a slot and launched by now.
            await env.sleep(_SLOT_WAIT_TIMEOUT_SECONDS * 3)
            manager_state = await manager_handle.query(
                MockProviderProfileManager.get_state
            )
            assert manager_state["resolved_profiles"] == []
            assert _managed_launch_requests == []

            await handle.signal("Resume")
            await _wait_for_managed_launch()
            manager_state = await manager_handle.query(
                MockProviderProfileManager.get_state
            )
            assert manager_state["resolved_profiles"] == ["default-managed"]
            await _complete_managed_run(handle)
            history = await handle.fetch_history()

    # A running manager is reused: admission never starts or resets one.
    assert _provider_profile_ensure_manager_count == 0
    assert _provider_profile_reset_manager_count == 0
    assert _admission_effects(
        history,
        {"pause", "resume", "sync_profiles", "request_slot", "slot_assigned", "launch"},
    ) == [
        "pause",
        "resume",
        "sync_profiles",
        "request_slot",
        "slot_assigned",
        "launch",
    ]
    await _replay_agent_run(history)


async def test_agent_run_paused_after_slot_grant_launches_only_after_resume():
    """A slot granted while paused does not launch, and the pause costs no budget."""
    from contextlib import AsyncExitStack

    budget_seconds = 600
    _reset_admission_counters()
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with AsyncExitStack() as stack:
            await _start_admission_workers(
                stack, env, manager=MockProviderProfileManager
            )
            manager_handle = await _start_admission_manager(
                env, MockProviderProfileManager, {"assign_slots": False}
            )
            handle = await env.client.start_workflow(
                MoonMindAgentRun.run,
                _admission_request(
                    "pause-after-slot",
                    timeout_policy={
                        "timeout_seconds": budget_seconds,
                        "execution_budget_mode": "flat",
                    },
                ),
                id="test-agent-run-paused-after-slot",
                task_queue=_ADMISSION_TASK_QUEUE,
            )
            await _wait_for_manager_requests(manager_handle, 1)

            await handle.signal("Pause")
            await handle.signal("slot_assigned", {"profile_id": "default-managed"})
            await env.sleep(30)
            assert _managed_launch_requests == []
            # Stay paused well past the run's whole execution budget.
            await env.sleep(budget_seconds * 6)
            assert _managed_launch_requests == []

            await handle.signal("Resume")
            await _wait_for_managed_launch()
            await _complete_managed_run(handle)
            history = await handle.fetch_history()

    assert _admission_effects(
        history, {"pause", "resume", "request_slot", "slot_assigned", "launch"}
    ) == [
        "request_slot",
        "pause",
        "slot_assigned",
        "resume",
        "launch",
    ]
    await _replay_agent_run(history)


@pytest.mark.parametrize(
    ("manager_state_mode", "expected_requests", "expected_ensures"),
    [
        # Already queued: re-signalling would duplicate the durable request.
        ("running", 1, 0),
        # Responsive but not holding this request: re-request, no restart.
        ("idle", 2, 0),
        # Gone: start it again, then re-request; leases are never reset.
        ("stopped", 2, 1),
    ],
)
async def test_slot_wait_timeout_recovers_according_to_manager_inspection(
    manager_state_mode, expected_requests, expected_ensures
):
    """A slot wait that times out inspects the manager before any recovery."""
    from contextlib import AsyncExitStack

    global _provider_profile_manager_state_mode

    _reset_admission_counters()
    _provider_profile_manager_state_mode = manager_state_mode
    try:
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with AsyncExitStack() as stack:
                await _start_admission_workers(
                    stack, env, manager=RuntimeUpdateProviderProfileManager
                )
                manager_handle = await _start_admission_manager(
                    env,
                    RuntimeUpdateProviderProfileManager,
                    {"assignable_profile_id": "never-assign"},
                )
                handle = await env.client.start_workflow(
                    MoonMindAgentRun.run,
                    _admission_request(
                        f"slot-timeout-{manager_state_mode}",
                        parameters={"priority": 7},
                    ),
                    id=f"test-agent-run-slot-timeout-{manager_state_mode}",
                    task_queue=_ADMISSION_TASK_QUEUE,
                )
                await _wait_for_manager_requests(manager_handle, 1)

                # The first inspection explains the wait; the second follows
                # the slot-wait timeout and decides recovery.
                await env.sleep(_SLOT_WAIT_TIMEOUT_SECONDS + 5)
                for _ in range(100):
                    if _provider_profile_manager_state_count >= 2:
                        break
                    await asyncio.sleep(0.05)
                # Let the recovery that follows the inspection settle without
                # reaching the next slot-wait timeout.
                await env.sleep(5)
                manager_state = await manager_handle.query(
                    RuntimeUpdateProviderProfileManager.get_state
                )

                await handle.cancel()
                with pytest.raises(WorkflowFailureError):
                    await handle.result()
                history = await handle.fetch_history()
    finally:
        _provider_profile_manager_state_mode = "running"

    assert _provider_profile_manager_state_count >= 2
    requests = manager_state["request_payloads"]
    assert len(requests) == expected_requests
    assert {request["execution_profile_ref"] for request in requests} == {
        "default-managed"
    }
    assert {request["priority"] for request in requests} == {7}
    assert _provider_profile_ensure_manager_count == expected_ensures
    assert _provider_profile_reset_manager_count == 0
    assert _managed_launch_requests == []
    await _replay_agent_run(history)


async def test_agent_run_starts_a_missing_manager_before_requesting_a_slot():
    """Admission starts an absent provider-profile manager instead of failing."""
    from contextlib import AsyncExitStack

    from temporalio.common import WorkflowIDConflictPolicy

    _reset_admission_counters()
    async with await WorkflowEnvironment.start_time_skipping() as env:

        @_activity.defn(name="provider_profile.ensure_manager")
        async def start_manager(request: dict) -> dict:
            global _provider_profile_ensure_manager_count
            _provider_profile_ensure_manager_count += 1
            started = await env.client.start_workflow(
                MockProviderProfileManager.run,
                {"runtime_id": request["runtime_id"]},
                id="provider-profile-manager:claude_code",
                task_queue=_ADMISSION_TASK_QUEUE,
                id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
            )
            return {"started": True, "workflow_id": started.id}

        activities = [
            (
                start_manager
                if activity is mock_provider_profile_ensure_manager
                else activity
            )
            for activity in _COMMON_AGENT_RUN_ACTIVITIES
        ]
        async with AsyncExitStack() as stack:
            await _start_admission_workers(
                stack, env, manager=MockProviderProfileManager, activities=activities
            )
            handle = await env.client.start_workflow(
                MoonMindAgentRun.run,
                _admission_request("missing-manager"),
                id="test-agent-run-missing-manager",
                task_queue=_ADMISSION_TASK_QUEUE,
            )
            await _wait_for_managed_launch()
            manager_state = await env.client.get_workflow_handle(
                "provider-profile-manager:claude_code"
            ).query(MockProviderProfileManager.get_state)
            await _complete_managed_run(handle)
            history = await handle.fetch_history()

    assert _provider_profile_ensure_manager_count == 1
    assert manager_state["resolved_profiles"] == ["default-managed"]
    # Without a parent, the launch binds to the AgentRun itself.
    assert (
        _managed_launch_requests[-1]["workflow_id"] == "test-agent-run-missing-manager"
    )
    await _replay_agent_run(history)


async def test_profile_edit_preempts_a_simultaneously_assigned_slot():
    """An edit that lands with the slot releases that slot and requests the new one."""
    from contextlib import AsyncExitStack

    _reset_admission_counters()
    inspection_entered = asyncio.Event()
    finish_inspection = asyncio.Event()

    @_activity.defn(name="provider_profile.manager_state")
    async def held_first_inspection(request: dict) -> dict:
        if not inspection_entered.is_set():
            inspection_entered.set()
            await finish_inspection.wait()
        return await mock_provider_profile_manager_state(request)

    activities = [
        (
            held_first_inspection
            if activity is mock_provider_profile_manager_state
            else activity
        )
        for activity in _COMMON_AGENT_RUN_ACTIVITIES
    ]
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with AsyncExitStack() as stack:
            await _start_admission_workers(
                stack,
                env,
                manager=RuntimeUpdateProviderProfileManager,
                activities=activities,
            )
            manager_handle = await _start_admission_manager(
                env,
                RuntimeUpdateProviderProfileManager,
                {"assignable_profile_id": "alternate-managed"},
            )
            handle = await env.client.start_workflow(
                MoonMindAgentRun.run,
                _admission_request(
                    "edit-races-slot", parameters={"profileId": "default-managed"}
                ),
                id="test-agent-run-edit-races-slot",
                task_queue=_ADMISSION_TASK_QUEUE,
            )
            # While the run inspects its slot wait, the old slot is granted and
            # the operator edits the profile: both land before the run looks.
            await asyncio.wait_for(inspection_entered.wait(), timeout=15)
            await handle.signal(
                "update_runtime_selection",
                {
                    "executionProfileRef": "alternate-managed",
                    "parametersPatch": {"profileId": "alternate-managed"},
                },
            )
            await handle.signal("slot_assigned", {"profile_id": "default-managed"})
            finish_inspection.set()

            await _wait_for_managed_launch()
            manager_state = await manager_handle.query(
                RuntimeUpdateProviderProfileManager.get_state
            )
            await _complete_managed_run(handle)
            history = await handle.fetch_history()

    assert _managed_launch_requests[-1]["request"]["executionProfileRef"] == (
        "alternate-managed"
    )
    assert [
        request["execution_profile_ref"]
        for request in manager_state["request_payloads"]
    ] == ["default-managed", "alternate-managed"]
    assert [release["profile_id"] for release in manager_state["release_payloads"]] == [
        "default-managed"
    ]
    assert _admission_effects(
        history, {"request_slot", "slot_assigned", "release_slot", "launch"}
    )[:6] == [
        "request_slot",
        "slot_assigned",
        "release_slot",
        "request_slot",
        "slot_assigned",
        "launch",
    ]
    await _replay_agent_run(history)


@pytest.mark.parametrize("edited_profile", ["late-managed", "missing-managed"])
async def test_slot_wait_profile_edit_is_validated_against_a_refreshed_snapshot(
    edited_profile,
):
    """An edited profile is judged by the current profile list, not the stale one."""
    from contextlib import AsyncExitStack

    _reset_admission_counters()
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with AsyncExitStack() as stack:
            await _start_admission_workers(
                stack, env, manager=RuntimeUpdateProviderProfileManager
            )
            manager_handle = await _start_admission_manager(
                env,
                RuntimeUpdateProviderProfileManager,
                {"assignable_profile_id": "late-managed"},
            )
            handle = await env.client.start_workflow(
                MoonMindAgentRun.run,
                _admission_request("edit-after-sync"),
                id=f"test-agent-run-edit-{edited_profile}",
                task_queue=_ADMISSION_TASK_QUEUE,
            )
            await _wait_for_manager_requests(manager_handle, 1)
            # The profile is created after the run took its first snapshot.
            _extra_provider_profile_ids.append("late-managed")
            await handle.signal(
                "update_runtime_selection",
                {
                    "executionProfileRef": edited_profile,
                    "parametersPatch": {"profileId": edited_profile},
                },
            )

            if edited_profile == "late-managed":
                await _wait_for_managed_launch()
                await _complete_managed_run(handle)
            else:
                with pytest.raises(WorkflowFailureError) as failure:
                    await asyncio.wait_for(handle.result(), timeout=15)
                assert failure.value.cause.type == "ProfileResolutionError"
                assert failure.value.cause.non_retryable
            manager_state = await manager_handle.query(
                RuntimeUpdateProviderProfileManager.get_state
            )
            history = await handle.fetch_history()

    requested = [
        request["execution_profile_ref"]
        for request in manager_state["request_payloads"]
    ]
    if edited_profile == "late-managed":
        assert requested == ["default-managed", "late-managed"]
        assert _managed_launch_requests[-1]["request"]["executionProfileRef"] == (
            "late-managed"
        )
    else:
        assert requested == ["default-managed"]
        assert _managed_launch_requests == []
    await _replay_agent_run(history)


@pytest.mark.asyncio
async def test_agent_run_reports_managed_429_retry_summary_to_parent():
    rate_limited_activities = [
        mock_publish_artifacts,
        mock_cancel,
        mock_provider_profile_list,
        mock_provider_profile_ensure_manager,
        mock_provider_profile_reset_manager,
        mock_provider_profile_manager_state,
        mock_agent_runtime_launch,
        mock_agent_runtime_build_launch_context,
        mock_agent_runtime_status_rate_limited,
        mock_agent_runtime_fetch_result_rate_limited,
    ]
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with (
            Worker(
                env.client,
                task_queue="agent-run-task-queue",
                workflows=[
                    MoonMindAgentRun,
                    MockProviderProfileManager,
                    TestAgentRunParent,
                ],
                activities=rate_limited_activities,
                workflow_runner=UnsandboxedWorkflowRunner(),
            ),
            Worker(
                env.client,
                task_queue=DEFAULT_ACTIVITY_CATALOG.resolve_activity(
                    "provider_profile.list"
                ).task_queue,
                activities=rate_limited_activities,
            ),
            Worker(
                env.client,
                task_queue=DEFAULT_ACTIVITY_CATALOG.resolve_activity(
                    "agent_runtime.launch"
                ).task_queue,
                activities=rate_limited_activities,
            ),
            Worker(
                env.client,
                task_queue=DEFAULT_ACTIVITY_CATALOG.resolve_activity(
                    "agent_runtime.cancel"
                ).task_queue,
                activities=[mock_cancel],
            ),
        ):
            request = AgentExecutionRequest(
                agent_kind="managed",
                agent_id="claude_code",
                execution_profile_ref="default-managed",
                correlation_id="corr-429",
                idempotency_key="idem-429",
            )

            manager_id = "provider-profile-manager:claude_code"
            await env.client.start_workflow(
                MockProviderProfileManager.run,
                {"runtime_id": "claude_code"},
                id=manager_id,
                task_queue="agent-run-task-queue",
            )

            parent_handle = await env.client.start_workflow(
                TestAgentRunParent.run,
                request,
                id="test-parent-managed-429",
                task_queue="agent-run-task-queue",
            )
            manager_handle = env.client.get_workflow_handle(manager_id)

            # NOTE: AgentRun no longer sends profile_assigned to its parent
            # (MoonLadderStudios/MoonMind#1089 R8); slot assignment is
            # observed through the manager, and retry readiness through the
            # cooldown/report loop below.
            parent_state = {}
            manager_state = {}
            for _ in range(60):
                parent_state = await parent_handle.query(TestAgentRunParent.get_state)
                manager_state = await manager_handle.query(
                    MockProviderProfileManager.get_state
                )
                if manager_state.get("cooldown_reports") and any(
                    "retry scheduled" in change["reason"].lower()
                    for change in parent_state.get("state_changes", [])
                ):
                    break
                await env.sleep(10)

            assert manager_state["cooldown_reports"], json.dumps(parent_state)
            assert manager_state["cooldown_reports"][-1]["cooldown_seconds"] == 900
            assert any(
                "retry scheduled" in change["reason"].lower()
                and "900s cooldown" in change["reason"].lower()
                for change in parent_state["state_changes"]
            )

            await parent_handle.cancel()
            with pytest.raises(WorkflowFailureError):
                await asyncio.wait_for(parent_handle.result(), timeout=10)

@pytest.mark.asyncio
async def test_managed_agent_runtime_selection_update_replaces_slot_wait_request():
    """Provider/model edits while awaiting slot should affect the active child."""
    _managed_launch_requests.clear()

    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with (
            Worker(
                env.client,
                task_queue="agent-run-task-queue-runtime-update",
                workflows=[MoonMindAgentRun, RuntimeUpdateProviderProfileManager],
                workflow_runner=UnsandboxedWorkflowRunner(),
            ),
            Worker(
                env.client,
                task_queue="mm.activity.artifacts",
                activities=_COMMON_AGENT_RUN_ACTIVITIES,
            ),
            Worker(
                env.client,
                task_queue="mm.activity.agent_runtime",
                activities=_COMMON_AGENT_RUN_ACTIVITIES,
            ),
            Worker(
                env.client,
                task_queue=DEFAULT_ACTIVITY_CATALOG.resolve_activity(
                    "agent_runtime.cancel"
                ).task_queue,
                activities=[mock_cancel],
            ),
        ):
            manager_id = "provider-profile-manager:claude_code"
            await env.client.start_workflow(
                RuntimeUpdateProviderProfileManager.run,
                {"runtime_id": "claude_code"},
                id=manager_id,
                task_queue="agent-run-task-queue-runtime-update",
            )
            manager_handle = env.client.get_workflow_handle(manager_id)
            child_id = "test-agent-runtime-selection-update"
            child_handle = await env.client.start_workflow(
                MoonMindAgentRun.run,
                AgentExecutionRequest(
                    agent_kind="managed",
                    agent_id="claude_code",
                    execution_profile_ref="default-managed",
                    correlation_id="corr-runtime-update",
                    idempotency_key="idem-runtime-update",
                    parameters={
                        "model": "old-model",
                        "profileId": "default-managed",
                    },
                ),
                id=child_id,
                task_queue="agent-run-task-queue-runtime-update",
            )
            await asyncio.sleep(0.1)

            await child_handle.signal(
                "update_runtime_selection",
                {
                    "executionProfileRef": "alternate-managed",
                    "model": "new-model",
                    "parametersPatch": {
                        "model": "new-model",
                        "profileId": "alternate-managed",
                    },
                },
            )

            for _ in range(80):
                if _managed_launch_requests:
                    break
                await asyncio.sleep(0.1)
            manager_state = await manager_handle.query(
                RuntimeUpdateProviderProfileManager.get_state
            )
            assert _managed_launch_requests, manager_state
            launched_request = _managed_launch_requests[-1]["request"]
            assert launched_request["executionProfileRef"] == "alternate-managed"
            assert launched_request["parameters"]["model"] == "new-model"
            assert launched_request["parameters"]["profileId"] == "alternate-managed"

            await child_handle.signal(
                MoonMindAgentRun.completion_signal,
                {"summary": "completed after runtime update"},
            )
            result = await child_handle.result()
            assert result.summary == "completed after runtime update"


@pytest.mark.asyncio
async def test_managed_agent_runtime_selection_update_switches_runtime_manager():
    """Runtime edits while awaiting a slot must move the request to the new manager."""
    _managed_launch_requests.clear()
    _managed_launch_requests.clear()

    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with (
            Worker(
                env.client,
                task_queue="agent-run-task-queue-runtime-manager-switch",
                workflows=[MoonMindAgentRun, RuntimeUpdateProviderProfileManager],
                workflow_runner=UnsandboxedWorkflowRunner(),
            ),
            Worker(
                env.client,
                task_queue="mm.activity.artifacts",
                activities=_COMMON_AGENT_RUN_ACTIVITIES,
            ),
            Worker(
                env.client,
                task_queue="mm.activity.agent_runtime",
                activities=_COMMON_AGENT_RUN_ACTIVITIES,
            ),
            Worker(
                env.client,
                task_queue=DEFAULT_ACTIVITY_CATALOG.resolve_activity(
                    "agent_runtime.cancel"
                ).task_queue,
                activities=[mock_cancel],
            ),
        ):
            claude_manager_id = "provider-profile-manager:claude_code"
            codex_manager_id = "provider-profile-manager:codex_cli"
            await env.client.start_workflow(
                RuntimeUpdateProviderProfileManager.run,
                {
                    "runtime_id": "claude_code",
                    "assignable_profile_id": "claude-after-edit",
                },
                id=claude_manager_id,
                task_queue="agent-run-task-queue-runtime-manager-switch",
            )
            await env.client.start_workflow(
                RuntimeUpdateProviderProfileManager.run,
                {
                    "runtime_id": "codex_cli",
                    "assignable_profile_id": "codex-not-yet-available",
                },
                id=codex_manager_id,
                task_queue="agent-run-task-queue-runtime-manager-switch",
            )
            claude_manager_handle = env.client.get_workflow_handle(
                claude_manager_id
            )
            codex_manager_handle = env.client.get_workflow_handle(codex_manager_id)

            child_id = "test-agent-runtime-manager-switch"
            child_handle = await env.client.start_workflow(
                MoonMindAgentRun.run,
                AgentExecutionRequest(
                    agent_kind="managed",
                    agent_id="claude_code",
                    execution_profile_ref="claude-managed",
                    correlation_id="corr-runtime-manager-switch",
                    idempotency_key="idem-runtime-manager-switch",
                    parameters={
                        "targetRuntime": "claude_code",
                        "profileId": "claude-managed",
                        "model": "old-model",
                    },
                ),
                id=child_id,
                task_queue="agent-run-task-queue-runtime-manager-switch",
            )
            await asyncio.sleep(0.1)

            await child_handle.signal(
                "update_runtime_selection",
                {
                    "targetRuntime": "codex_cli",
                    "executionProfileRef": "codex-managed",
                    "model": "new-model",
                    "parametersPatch": {
                        "targetRuntime": "codex_cli",
                        "profileId": "codex-managed",
                        "model": "new-model",
                        "workflow": {
                            "runtime": {
                                "mode": "codex_cli",
                                "profileId": "codex-managed",
                            }
                        },
                    },
                },
            )

            for _ in range(80):
                codex_state = await codex_manager_handle.query(
                    RuntimeUpdateProviderProfileManager.get_state
                )
                if codex_state["pending_requests"]:
                    break
                await asyncio.sleep(0.1)

            claude_state = await claude_manager_handle.query(
                RuntimeUpdateProviderProfileManager.get_state
            )
            codex_state = await codex_manager_handle.query(
                RuntimeUpdateProviderProfileManager.get_state
            )
            assert claude_state["pending_requests"] == []
            assert any(
                payload.get("requester_workflow_id") == child_id
                for payload in claude_state["release_payloads"]
            )
            assert codex_state["request_payloads"]
            assert codex_state["pending_requests"]
            assert not _managed_launch_requests
            codex_request = codex_state["request_payloads"][-1]
            assert codex_request["requester_workflow_id"] == child_id
            assert codex_request["runtime_id"] == "codex_cli"
            assert codex_request["execution_profile_ref"] == "codex-managed"

            await child_handle.cancel()
            with pytest.raises(WorkflowFailureError):
                await child_handle.result()


@pytest.mark.asyncio
async def test_managed_agent_runtime_switch_detaches_incompatible_session_before_launch():
    """A queued Codex retry switched to Claude must not launch a mixed request."""
    _managed_launch_requests.clear()

    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with (
            Worker(
                env.client,
                task_queue="agent-run-task-queue-session-runtime-switch",
                workflows=[MoonMindAgentRun, RuntimeUpdateProviderProfileManager],
                workflow_runner=UnsandboxedWorkflowRunner(),
            ),
            Worker(
                env.client,
                task_queue="mm.activity.artifacts",
                activities=_COMMON_AGENT_RUN_ACTIVITIES,
            ),
            Worker(
                env.client,
                task_queue="mm.activity.agent_runtime",
                activities=_COMMON_AGENT_RUN_ACTIVITIES,
            ),
            Worker(
                env.client,
                task_queue=DEFAULT_ACTIVITY_CATALOG.resolve_activity(
                    "agent_runtime.cancel"
                ).task_queue,
                activities=[mock_cancel],
            ),
        ):
            codex_manager_id = "provider-profile-manager:codex_cli"
            claude_manager_id = "provider-profile-manager:claude_code"
            await env.client.start_workflow(
                RuntimeUpdateProviderProfileManager.run,
                {
                    "runtime_id": "codex_cli",
                    "assignable_profile_id": "hold-codex-slot",
                },
                id=codex_manager_id,
                task_queue="agent-run-task-queue-session-runtime-switch",
            )
            await env.client.start_workflow(
                RuntimeUpdateProviderProfileManager.run,
                {
                    "runtime_id": "claude_code",
                    "assignable_profile_id": "*",
                },
                id=claude_manager_id,
                task_queue="agent-run-task-queue-session-runtime-switch",
            )

            child_id = "test-agent-session-runtime-switch"
            child_handle = await env.client.start_workflow(
                MoonMindAgentRun.run,
                AgentExecutionRequest(
                    agentKind="managed",
                    agentId="codex_cli",
                    executionProfileRef="default-managed",
                    correlationId="corr-session-runtime-switch",
                    idempotencyKey="idem-session-runtime-switch",
                    managedSession={
                        "workflowId": "task:session:codex_cli",
                        "agentRunId": "task",
                        "sessionId": "sess:task:codex_cli",
                        "sessionEpoch": 2,
                        "runtimeId": "codex_cli",
                        "executionProfileRef": "default-managed",
                    },
                    stepExecution={
                        "schemaVersion": "v1",
                        "workflowId": "task",
                        "runId": "run",
                        "logicalStepId": "node-1",
                        "executionOrdinal": 2,
                        "stepExecutionId": "task:run:node-1:execution:2",
                        "reason": "runtime_recovered",
                        "runtimeContextPolicy": "fresh_agent_run",
                        "runtimeSelection": {
                            "runtimeId": "codex_cli",
                            "agentKind": "managed",
                            "model": "gpt-5.6-sol",
                            "effort": "high",
                            "executionProfileRef": "default-managed",
                            "skillId": "pr-resolver",
                        },
                        "runtimeSessionReset": {
                            "resolvedPolicy": "fresh_agent_run",
                        },
                    },
                    parameters={
                        "targetRuntime": "codex_cli",
                        "model": "gpt-5.6-sol",
                        "effort": "high",
                        "profileId": "default-managed",
                    },
                ),
                id=child_id,
                task_queue="agent-run-task-queue-session-runtime-switch",
            )

            codex_manager_handle = env.client.get_workflow_handle(codex_manager_id)
            for _ in range(80):
                codex_state = await codex_manager_handle.query(
                    RuntimeUpdateProviderProfileManager.get_state
                )
                if codex_state["pending_requests"]:
                    break
                await asyncio.sleep(0.1)

            await child_handle.signal(
                "update_runtime_selection",
                {
                    "targetRuntime": "claude_code",
                    "model": "claude-opus-4-7",
                    "effort": "high",
                    "parametersPatch": {
                        "targetRuntime": "claude_code",
                        "model": "claude-opus-4-7",
                        "workflow": {
                            "runtime": {
                                "mode": "claude_code",
                            }
                        },
                    },
                },
            )

            for _ in range(80):
                if _managed_launch_requests:
                    break
                await asyncio.sleep(0.1)

            claude_manager_handle = env.client.get_workflow_handle(
                claude_manager_id
            )
            claude_state = await claude_manager_handle.query(
                RuntimeUpdateProviderProfileManager.get_state
            )
            assert _managed_launch_requests, {
                "child": str((await child_handle.describe()).status),
                "codexManager": await codex_manager_handle.query(
                    RuntimeUpdateProviderProfileManager.get_state
                ),
                "claudeManager": claude_state,
            }
            launched_request = _managed_launch_requests[-1]["request"]
            assert launched_request["agentId"] == "claude_code"
            assert launched_request.get("managedSession") is None
            assert launched_request["stepExecution"]["runtimeSessionReset"] is None
            assert launched_request["stepExecution"]["runtimeSelection"] == {
                "runtimeId": "claude_code",
                "agentKind": "managed",
                "model": "claude-opus-4-7",
                "effort": "high",
                "executionProfileRef": "default-managed",
                "skillId": "pr-resolver",
            }

            await child_handle.signal(
                MoonMindAgentRun.completion_signal,
                {"summary": "completed after safe runtime switch"},
            )
            result = await child_handle.result()
            assert result.summary == "completed after safe runtime switch"


@pytest.mark.asyncio
async def test_managed_agent_profile_switch_detaches_existing_session_before_launch():
    """A queued Codex retry must not reuse a session from the previous profile."""
    _managed_launch_requests.clear()

    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with (
            Worker(
                env.client,
                task_queue="agent-run-task-queue-session-profile-switch",
                workflows=[MoonMindAgentRun, RuntimeUpdateProviderProfileManager],
                workflow_runner=UnsandboxedWorkflowRunner(),
            ),
            Worker(
                env.client,
                task_queue="mm.activity.artifacts",
                activities=_COMMON_AGENT_RUN_ACTIVITIES,
            ),
            Worker(
                env.client,
                task_queue="mm.activity.agent_runtime",
                activities=_COMMON_AGENT_RUN_ACTIVITIES,
            ),
            Worker(
                env.client,
                task_queue=DEFAULT_ACTIVITY_CATALOG.resolve_activity(
                    "agent_runtime.cancel"
                ).task_queue,
                activities=[mock_cancel],
            ),
        ):
            manager_id = "provider-profile-manager:codex_cli"
            await env.client.start_workflow(
                RuntimeUpdateProviderProfileManager.run,
                {
                    "runtime_id": "codex_cli",
                    "assignable_profile_id": "alternate-managed",
                },
                id=manager_id,
                task_queue="agent-run-task-queue-session-profile-switch",
            )

            child_id = "test-agent-session-profile-switch"
            child_handle = await env.client.start_workflow(
                MoonMindAgentRun.run,
                AgentExecutionRequest(
                    agentKind="managed",
                    agentId="codex_cli",
                    executionProfileRef="default-managed",
                    correlationId="corr-session-profile-switch",
                    idempotencyKey="idem-session-profile-switch",
                    managedSession={
                        "workflowId": "task:session:codex_cli",
                        "agentRunId": "task",
                        "sessionId": "sess:task:codex_cli",
                        "sessionEpoch": 2,
                        "runtimeId": "codex_cli",
                        "executionProfileRef": "default-managed",
                    },
                    stepExecution={
                        "schemaVersion": "v1",
                        "workflowId": "task",
                        "runId": "run",
                        "logicalStepId": "node-1",
                        "executionOrdinal": 2,
                        "stepExecutionId": "task:run:node-1:execution:2",
                        "reason": "runtime_recovered",
                        "runtimeContextPolicy": "fresh_agent_run",
                        "runtimeSelection": {
                            "runtimeId": "codex_cli",
                            "agentKind": "managed",
                            "model": "gpt-5.6-sol",
                            "effort": "high",
                            "executionProfileRef": "default-managed",
                            "skillId": "pr-resolver",
                        },
                        "runtimeSessionReset": {
                            "resolvedPolicy": "fresh_agent_run",
                        },
                    },
                    parameters={
                        "targetRuntime": "codex_cli",
                        "model": "gpt-5.6-sol",
                        "effort": "high",
                        "profileId": "default-managed",
                        "metadata": {
                            "moonmind": {
                                "deferManagedSessionUntilSlot": {
                                    "agentRunId": "task",
                                }
                            }
                        },
                    },
                ),
                id=child_id,
                task_queue="agent-run-task-queue-session-profile-switch",
            )

            manager_handle = env.client.get_workflow_handle(manager_id)
            for _ in range(80):
                manager_state = await manager_handle.query(
                    RuntimeUpdateProviderProfileManager.get_state
                )
                if manager_state["pending_requests"]:
                    break
                await asyncio.sleep(0.1)

            await child_handle.signal(
                "update_runtime_selection",
                {
                    "targetRuntime": "codex_cli",
                    "executionProfileRef": "alternate-managed",
                    "parametersPatch": {
                        "profileId": "alternate-managed",
                        "workflow": {
                            "runtime": {
                                "mode": "codex_cli",
                                "profileId": "alternate-managed",
                            }
                        },
                    },
                },
            )

            for _ in range(80):
                if _managed_launch_requests:
                    break
                await asyncio.sleep(0.1)

            assert _managed_launch_requests, await manager_handle.query(
                RuntimeUpdateProviderProfileManager.get_state
            )
            launched_request = _managed_launch_requests[-1]["request"]
            assert launched_request["agentId"] == "codex_cli"
            assert launched_request.get("managedSession") is None
            assert launched_request["executionProfileRef"] == "alternate-managed"
            assert launched_request["stepExecution"]["runtimeSessionReset"] is None
            assert launched_request["stepExecution"]["runtimeSelection"][
                "executionProfileRef"
            ] == "alternate-managed"

            await child_handle.signal(
                MoonMindAgentRun.completion_signal,
                {"summary": "completed after safe profile switch"},
            )
            result = await child_handle.result()
            assert result.summary == "completed after safe profile switch"


@pytest.mark.asyncio
async def test_managed_agent_model_update_keeps_simultaneously_assigned_slot():
    """Model-only edits racing with slot assignment must keep the acquired slot."""
    _managed_launch_requests.clear()

    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with (
            Worker(
                env.client,
                task_queue="agent-run-task-queue-runtime-update-model",
                workflows=[MoonMindAgentRun, RuntimeUpdateProviderProfileManager],
                workflow_runner=UnsandboxedWorkflowRunner(),
            ),
            Worker(
                env.client,
                task_queue="mm.activity.artifacts",
                activities=_COMMON_AGENT_RUN_ACTIVITIES,
            ),
            Worker(
                env.client,
                task_queue="mm.activity.agent_runtime",
                activities=_COMMON_AGENT_RUN_ACTIVITIES,
            ),
            Worker(
                env.client,
                task_queue=DEFAULT_ACTIVITY_CATALOG.resolve_activity(
                    "agent_runtime.cancel"
                ).task_queue,
                activities=[mock_cancel],
            ),
        ):
            manager_id = "provider-profile-manager:claude_code"
            await env.client.start_workflow(
                RuntimeUpdateProviderProfileManager.run,
                {
                    "runtime_id": "claude_code",
                    "assign_then_update_model": "new-model",
                },
                id=manager_id,
                task_queue="agent-run-task-queue-runtime-update-model",
            )
            manager_handle = env.client.get_workflow_handle(manager_id)
            child_handle = await env.client.start_workflow(
                MoonMindAgentRun.run,
                AgentExecutionRequest(
                    agent_kind="managed",
                    agent_id="claude_code",
                    execution_profile_ref="default-managed",
                    correlation_id="corr-runtime-update-model",
                    idempotency_key="idem-runtime-update-model",
                    parameters={
                        "model": "old-model",
                        "profileId": "default-managed",
                    },
                ),
                id="test-agent-runtime-selection-model-update",
                task_queue="agent-run-task-queue-runtime-update-model",
            )

            for _ in range(80):
                if _managed_launch_requests:
                    break
                await asyncio.sleep(0.1)
            manager_state = await manager_handle.query(
                RuntimeUpdateProviderProfileManager.get_state
            )
            assert _managed_launch_requests, manager_state
            launched_request = _managed_launch_requests[-1]["request"]
            assert launched_request["executionProfileRef"] == "default-managed"
            assert launched_request["parameters"]["model"] == "new-model"
            assert manager_state["release_payloads"] == []
            assert len(manager_state["request_payloads"]) == 1

            await child_handle.signal(
                MoonMindAgentRun.completion_signal,
                {"summary": "completed after model update"},
            )
            result = await child_handle.result()
            assert result.summary == "completed after model update"


@pytest.mark.asyncio
async def test_agent_run_binds_managed_launch_to_parent_workflow_for_new_histories():
    _managed_launch_requests.clear()

    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with (
            Worker(
                env.client,
                task_queue="agent-run-task-queue",
                workflows=[
                    MoonMindAgentRun,
                    MockProviderProfileManager,
                    TestAgentRunParent,
                ],
                activities=_COMMON_AGENT_RUN_ACTIVITIES,
                workflow_runner=UnsandboxedWorkflowRunner(),
            ),
            Worker(
                env.client,
                task_queue=DEFAULT_ACTIVITY_CATALOG.resolve_activity(
                    "provider_profile.list"
                ).task_queue,
                activities=_COMMON_AGENT_RUN_ACTIVITIES,
            ),
            Worker(
                env.client,
                task_queue=DEFAULT_ACTIVITY_CATALOG.resolve_activity(
                    "agent_runtime.launch"
                ).task_queue,
                activities=_COMMON_AGENT_RUN_ACTIVITIES,
            ),
            Worker(
                env.client,
                task_queue=DEFAULT_ACTIVITY_CATALOG.resolve_activity(
                    "agent_runtime.cancel"
                ).task_queue,
                activities=[mock_cancel],
            ),
        ):
            request = AgentExecutionRequest(
                agent_kind="managed",
                agent_id="claude_code",
                execution_profile_ref="default-managed",
                correlation_id="corr-parent-bind",
                idempotency_key="idem-parent-bind",
            )

            manager_id = "provider-profile-manager:claude_code"
            await env.client.start_workflow(
                MockProviderProfileManager.run,
                {"runtime_id": "claude_code"},
                id=manager_id,
                task_queue="agent-run-task-queue",
            )

            parent_handle = await env.client.start_workflow(
                TestAgentRunParent.run,
                request,
                id="test-parent-managed-binding",
                task_queue="agent-run-task-queue",
            )
            child_handle = env.client.get_workflow_handle(
                "test-parent-managed-binding:child"
            )

            for _ in range(30):
                if _managed_launch_requests:
                    break
                await asyncio.sleep(0.1)

            assert _managed_launch_requests, "managed launch activity was not invoked"
            assert (
                _managed_launch_requests[-1]["workflow_id"]
                == "test-parent-managed-binding"
            )
            assert (
                _managed_launch_requests[-1]["profile_tier_policy_version"]
                == MANAGED_RUNTIME_PROFILE_TIER_POLICY_VERSION
            )

            await child_handle.signal(
                MoonMindAgentRun.completion_signal,
                {"summary": "Success"},
            )

            result = await parent_handle.result()

            assert isinstance(result, AgentRunResult)
            assert result.summary == "Success"


@pytest.mark.asyncio
async def test_agent_run_reconciles_managed_completion_during_no_progress_grace(
    monkeypatch,
):
    global _managed_status_mode, _managed_status_poll_count, _managed_fetch_result_count
    _managed_launch_requests.clear()
    _managed_status_mode = "silent_then_completed"
    _managed_status_poll_count = 0
    _managed_fetch_result_count = 0

    def test_policy(request: AgentExecutionRequest, **_options) -> dict[str, Any]:
        return {
            "runtime": request.agent_id,
            "noProgressTimeoutSeconds": 1,
            "noProgressGraceSeconds": 5,
            "stuckAction": "request_intervention",
            "retryPolicy": "test_managed_grace_reconciliation",
        }

    monkeypatch.setattr(
        MoonMindAgentRun,
        "_resiliency_policy_for_request",
        staticmethod(test_policy),
    )

    try:
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with (
                Worker(
                    env.client,
                    task_queue="agent-run-task-queue",
                    workflows=[
                        MoonMindAgentRun,
                        MockProviderProfileManager,
                        TestAgentRunParent,
                    ],
                    workflow_runner=UnsandboxedWorkflowRunner(),
                ),
                Worker(
                    env.client,
                    task_queue="mm.activity.artifacts",
                    activities=[
                        mock_provider_profile_list,
                        mock_provider_profile_ensure_manager,
                        mock_provider_profile_reset_manager,
                        mock_provider_profile_manager_state,
                    ],
                ),
                Worker(
                    env.client,
                    task_queue="mm.activity.agent_runtime",
                    activities=[
                        mock_agent_runtime_build_launch_context,
                        mock_agent_runtime_launch,
                        mock_agent_runtime_status,
                        mock_agent_runtime_fetch_result,
                        mock_publish_artifacts,
                        mock_cancel,
                    ],
                ),
                Worker(
                    env.client,
                    task_queue=DEFAULT_ACTIVITY_CATALOG.resolve_activity(
                        "agent_runtime.cancel"
                    ).task_queue,
                    activities=[mock_cancel],
                ),
            ):
                manager_id = "provider-profile-manager:claude_code"
                await env.client.start_workflow(
                    MockProviderProfileManager.run,
                    {"runtime_id": "claude_code"},
                    id=manager_id,
                    task_queue="agent-run-task-queue",
                )

                parent_handle = await env.client.start_workflow(
                    TestAgentRunParent.run,
                    AgentExecutionRequest(
                        agent_kind="managed",
                        agent_id="claude_code",
                        execution_profile_ref="default-managed",
                        correlation_id="managed-grace:corr",
                        idempotency_key="managed-grace:idem",
                    ),
                    id="test-parent-managed-no-progress-grace",
                    task_queue="agent-run-task-queue",
                )

                result = await asyncio.wait_for(parent_handle.result(), timeout=15)
                parent_state = await parent_handle.query(TestAgentRunParent.get_state)

        assert isinstance(result, AgentRunResult)
        assert result.failure_class is None
        assert result.provider_error_code is None
        assert result.summary == "Managed run completed during no-progress grace."
        assert result.metadata["resiliencyPolicy"]["retryPolicy"] == (
            "test_managed_grace_reconciliation"
        )
        assert _managed_status_poll_count >= 3
        assert _managed_fetch_result_count == 1
        assert not any(
            change["state"] == "intervention_requested"
            for change in parent_state["state_changes"]
        )
    finally:
        _managed_status_mode = "default"


@pytest.mark.asyncio
async def test_agent_run_relaunches_lost_managed_process_in_same_workspace(
    monkeypatch,
):
    global _managed_status_mode, _managed_status_poll_count, _managed_fetch_result_count
    _managed_launch_requests.clear()
    _managed_status_mode = "process_lost_then_completed"
    _managed_status_poll_count = 0
    _managed_fetch_result_count = 0
    # The restored-workspace read belongs to the launch Activity; the workflow
    # task, including its replay, must not touch the run store.
    rejected_store_calls = forbid_run_store_io_in_workflow_tasks(monkeypatch)

    try:
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with (
                Worker(
                    env.client,
                    task_queue="agent-run-task-queue",
                    workflows=[MoonMindAgentRun, MockProviderProfileManager],
                    workflow_runner=UnsandboxedWorkflowRunner(),
                ),
                Worker(
                    env.client,
                    task_queue="mm.activity.artifacts",
                    activities=[
                        mock_provider_profile_list,
                        mock_provider_profile_ensure_manager,
                        mock_provider_profile_reset_manager,
                        mock_provider_profile_manager_state,
                    ],
                ),
                Worker(
                    env.client,
                    task_queue="mm.activity.agent_runtime",
                    activities=[
                        mock_agent_runtime_build_launch_context,
                        mock_agent_runtime_launch,
                        mock_agent_runtime_status,
                        mock_agent_runtime_fetch_result,
                        mock_publish_artifacts,
                        mock_cancel,
                    ],
                ),
                Worker(
                    env.client,
                    task_queue=DEFAULT_ACTIVITY_CATALOG.resolve_activity(
                        "agent_runtime.cancel"
                    ).task_queue,
                    activities=[mock_cancel],
                ),
            ):
                manager_id = "provider-profile-manager:claude_code"
                await env.client.start_workflow(
                    MockProviderProfileManager.run,
                    {"runtime_id": "claude_code"},
                    id=manager_id,
                    task_queue="agent-run-task-queue",
                )

                handle = await env.client.start_workflow(
                    MoonMindAgentRun.run,
                    AgentExecutionRequest(
                        agent_kind="managed",
                        agent_id="claude_code",
                        execution_profile_ref="default-managed",
                        instruction_ref="Implement the requested change.",
                        correlation_id="managed-process-loss:corr",
                        idempotency_key="managed-process-loss:idem",
                        parameters={"model": "test-model"},
                    ),
                    id="test-agent-managed-process-loss-recovery",
                    task_queue="agent-run-task-queue",
                )
                result = await asyncio.wait_for(handle.result(), timeout=15)
                history = await handle.fetch_history()

        await _replay_agent_run(history)
        assert rejected_store_calls == []
        assert result.failure_class is None
        assert result.summary == (
            "Replacement process recovered the durable workspace."
        )
        assert result.metadata["managedProcessLossRecoveryOutcome"] == "recovered"
        assert result.metadata["managedProcessLossRecoveryCount"] == 1
        assert len(_managed_launch_requests) == 2
        first_launch = _managed_launch_requests[0]
        first = first_launch["request"]
        replacement = _managed_launch_requests[1]["request"]
        assert replacement["executionProfileRef"] == first["executionProfileRef"]
        assert replacement["parameters"] == first["parameters"]
        assert replacement["idempotencyKey"] == first["idempotencyKey"]
        assert replacement["workspaceSpec"]["workspaceLocator"] == {
            "kind": "managed_runtime",
            "runtimeId": "claude_code",
            "agentRunId": first_launch["run_id"],
            "relativePath": "repo",
        }
        # The launch Activity resolves the restored workspace from its own
        # store and checks ownership against these workflow identities.
        replacement_launch = _managed_launch_requests[1]
        assert replacement_launch["run_id"] == first_launch["run_id"]
        assert replacement_launch["workspace_path"] is None
        assert set(replacement_launch["restored_workspace_workflow_ids"]) == {
            "test-agent-managed-process-loss-recovery",
            "managed-process-loss:corr",
        }
    finally:
        _managed_status_mode = "default"


@pytest.mark.asyncio
async def test_agent_run_reconciles_managed_quota_after_no_progress_cancel(
    monkeypatch,
):
    global _managed_status_mode, _managed_status_poll_count
    global _managed_fetch_result_count, _managed_cancel_count
    _managed_launch_requests.clear()
    _managed_status_mode = "silent_then_rate_limited_after_cancel"
    _managed_status_poll_count = 0
    _managed_fetch_result_count = 0
    _managed_cancel_count = 0

    def test_policy(request: AgentExecutionRequest, **_options) -> dict[str, Any]:
        return {
            "runtime": request.agent_id,
            "noProgressTimeoutSeconds": 1,
            "noProgressGraceSeconds": 1,
            "stuckAction": "request_intervention",
            "retryPolicy": "test_managed_cancel_fetch_rate_limit",
        }

    monkeypatch.setattr(
        MoonMindAgentRun,
        "_resiliency_policy_for_request",
        staticmethod(test_policy),
    )

    try:
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with (
                Worker(
                    env.client,
                    task_queue="agent-run-task-queue",
                    workflows=[
                        MoonMindAgentRun,
                        MockProviderProfileManager,
                        TestAgentRunParent,
                    ],
                    workflow_runner=UnsandboxedWorkflowRunner(),
                ),
                Worker(
                    env.client,
                    task_queue="mm.activity.artifacts",
                    activities=[
                        mock_provider_profile_list,
                        mock_provider_profile_ensure_manager,
                        mock_provider_profile_reset_manager,
                        mock_provider_profile_manager_state,
                    ],
                ),
                Worker(
                    env.client,
                    task_queue="mm.activity.agent_runtime",
                    activities=[
                        mock_agent_runtime_build_launch_context,
                        mock_agent_runtime_launch,
                        mock_agent_runtime_status,
                        mock_agent_runtime_fetch_result,
                        mock_publish_artifacts,
                        mock_cancel,
                    ],
                ),
                Worker(
                    env.client,
                    task_queue=DEFAULT_ACTIVITY_CATALOG.resolve_activity(
                        "agent_runtime.cancel"
                    ).task_queue,
                    activities=[mock_cancel],
                ),
            ):
                manager_id = "provider-profile-manager:claude_code"
                await env.client.start_workflow(
                    MockProviderProfileManager.run,
                    {"runtime_id": "claude_code"},
                    id=manager_id,
                    task_queue="agent-run-task-queue",
                )
                manager_handle = env.client.get_workflow_handle(manager_id)

                parent_handle = await env.client.start_workflow(
                    TestAgentRunParent.run,
                    AgentExecutionRequest(
                        agent_kind="managed",
                        agent_id="claude_code",
                        execution_profile_ref="default-managed",
                        correlation_id="managed-quota-after-cancel:corr",
                        idempotency_key="managed-quota-after-cancel:idem",
                    ),
                    id="test-parent-managed-quota-after-cancel",
                    task_queue="agent-run-task-queue",
                )

                await env.sleep(50)

                manager_state = {}
                parent_state = {}
                for _ in range(20):
                    manager_state = await manager_handle.query(
                        MockProviderProfileManager.get_state
                    )
                    parent_state = await parent_handle.query(
                        TestAgentRunParent.get_state
                    )
                    if manager_state.get("cooldown_reports") and any(
                        "retry scheduled" in change["reason"].lower()
                        for change in parent_state.get("state_changes", [])
                    ):
                        break
                    await asyncio.sleep(0.1)

                debug_state = {
                    "cancel_count": _managed_cancel_count,
                    "fetch_count": _managed_fetch_result_count,
                    "status_polls": _managed_status_poll_count,
                    "manager_state": manager_state,
                    "parent_state": parent_state,
                }
                assert _managed_cancel_count >= 1, debug_state
                assert _managed_fetch_result_count >= 2, debug_state
                assert manager_state["cooldown_reports"], debug_state
                assert manager_state["cooldown_reports"][-1]["cooldown_seconds"] == 900
                assert not any(
                    change["state"] == "intervention_requested"
                    for change in parent_state["state_changes"]
                )
                assert any(
                    "retry scheduled" in change["reason"].lower()
                    and "900s cooldown" in change["reason"].lower()
                    for change in parent_state["state_changes"]
                )

                await parent_handle.cancel()
                with pytest.raises(WorkflowFailureError):
                    await parent_handle.result()
    finally:
        _managed_status_mode = "default"
        _managed_cancel_count = 0


async def test_cancellation_releases_provider_profile_slot():
    """Cancelling a running managed AgentRun releases its provider-profile slot.

    AgentRun's own cancellation handler signals ``release_slot`` to the
    manager, so the slot is freed without a MoonMind.UserWorkflow parent and
    without waiting for the manager's lease-holder verification.
    """
    _managed_launch_requests.clear()
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with (
            Worker(
                env.client,
                task_queue="agent-run-task-queue",
                workflows=[MoonMindAgentRun, MockProviderProfileManager],
                activities=_COMMON_AGENT_RUN_ACTIVITIES,
                workflow_runner=UnsandboxedWorkflowRunner(),
            ),
            Worker(
                env.client,
                task_queue=DEFAULT_ACTIVITY_CATALOG.resolve_activity(
                    "provider_profile.list"
                ).task_queue,
                activities=_COMMON_AGENT_RUN_ACTIVITIES,
            ),
            Worker(
                env.client,
                task_queue=DEFAULT_ACTIVITY_CATALOG.resolve_activity(
                    "agent_runtime.launch"
                ).task_queue,
                activities=_COMMON_AGENT_RUN_ACTIVITIES,
            ),
            Worker(
                env.client,
                task_queue=DEFAULT_ACTIVITY_CATALOG.resolve_activity(
                    "agent_runtime.cancel"
                ).task_queue,
                activities=[mock_cancel],
            ),
        ):
            request = AgentExecutionRequest(
                agent_kind="managed",
                agent_id="claude_code",
                execution_profile_ref="default-managed",
                correlation_id="corr-cancel-slot",
                idempotency_key="idem-cancel-slot",
            )
            manager_handle = await env.client.start_workflow(
                MockProviderProfileManager.run,
                {"runtime_id": request.agent_id, "assign_slots": True},
                id="provider-profile-manager:claude_code",
                task_queue="agent-run-task-queue",
            )
            agent_handle = await env.client.start_workflow(
                MoonMindAgentRun.run,
                request,
                id="test-workflow-cancel-slot",
                task_queue="agent-run-task-queue",
            )

            # Cancel only once the run holds the slot and its agent is running.
            async with asyncio.timeout(15):
                while True:
                    manager_state = await manager_handle.query("get_state")
                    if (
                        manager_state["leases"].get("default-managed")
                        == "test-workflow-cancel-slot"
                        and _managed_launch_requests
                    ):
                        break
                    await asyncio.sleep(0.05)

            await agent_handle.cancel()
            with pytest.raises(WorkflowFailureError):
                await asyncio.wait_for(agent_handle.result(), timeout=15)

            manager_state = await manager_handle.query("get_state")
            assert "default-managed" not in manager_state["leases"], manager_state


async def test_cancellation_during_a_status_activity_cancels_the_launched_agent():
    """A cancellation that lands mid-Activity still stops the launched runtime.

    Temporal resolves the in-flight ``agent_runtime.status`` Activity as
    ``ActivityError`` with a ``CancelledError`` cause. It must reach the
    cancellation cleanup that calls ``agent_runtime.cancel``, not the generic
    failure handler (MoonLadderStudios/MoonMind#5484).
    """
    global _managed_cancel_count
    _managed_launch_requests.clear()
    _managed_cancel_count = 0
    status_entered = asyncio.Event()

    @_activity.defn(name="agent_runtime.status")
    async def hold_status(request: dict) -> dict:
        # Keep the post-launch status poll in flight until cancellation. The
        # heartbeat lets the worker observe its server-side cancellation.
        status_entered.set()
        while True:
            _activity.heartbeat()
            await asyncio.sleep(0.01)

    activities = [
        hold_status if item is mock_agent_runtime_status else item
        for item in _COMMON_AGENT_RUN_ACTIVITIES
    ]
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with (
            Worker(
                env.client,
                task_queue="agent-run-task-queue",
                workflows=[MoonMindAgentRun, MockProviderProfileManager],
                activities=activities,
                workflow_runner=UnsandboxedWorkflowRunner(),
            ),
            Worker(
                env.client,
                task_queue=DEFAULT_ACTIVITY_CATALOG.resolve_activity(
                    "provider_profile.list"
                ).task_queue,
                activities=activities,
            ),
            Worker(
                env.client,
                task_queue=DEFAULT_ACTIVITY_CATALOG.resolve_activity(
                    "agent_runtime.launch"
                ).task_queue,
                activities=activities,
            ),
            Worker(
                env.client,
                task_queue=DEFAULT_ACTIVITY_CATALOG.resolve_activity(
                    "agent_runtime.cancel"
                ).task_queue,
                activities=[mock_cancel],
            ),
        ):
            request = AgentExecutionRequest(
                agent_kind="managed",
                agent_id="claude_code",
                execution_profile_ref="default-managed",
                correlation_id="corr-cancel-status",
                idempotency_key="idem-cancel-status",
            )
            await env.client.start_workflow(
                MockProviderProfileManager.run,
                {"runtime_id": request.agent_id, "assign_slots": True},
                id="provider-profile-manager:claude_code",
                task_queue="agent-run-task-queue",
            )
            handle = await env.client.start_workflow(
                MoonMindAgentRun.run,
                request,
                id="test-workflow-cancel-during-status",
                task_queue="agent-run-task-queue",
            )

            await asyncio.wait_for(status_entered.wait(), timeout=15)
            assert _managed_launch_requests
            await handle.cancel()
            with pytest.raises(WorkflowFailureError):
                await asyncio.wait_for(handle.result(), timeout=15)

            assert _managed_cancel_count == 1
            history = await handle.fetch_history()
    await Replayer(
        workflows=[MoonMindAgentRun],
        workflow_runner=UnsandboxedWorkflowRunner(),
    ).replay_workflow(history)


# ── OpenRouter-specific integration tests (Phase 2) ──


def _complete_openrouter_profile_fixture(payload: dict) -> dict:
    """Supply the registered composite credential contract used by real profiles."""
    for profile in payload["profiles"]:
        if profile["provider_id"] != "openrouter":
            continue
        profile.update(
            {
                "auth_state": "connected",
                "last_auth_method": "api_key",
                "env_template": {
                    "OPENROUTER_API_KEY": {"from_secret_ref": "provider_api_key"}
                },
                "file_templates": [
                    {
                        "path": "{{runtime_support_dir}}/codex-home/config.toml",
                        "format": "toml",
                        "merge_strategy": "replace",
                        "content_template": {"model_provider": "openrouter"},
                    }
                ],
                "home_path_overrides": {
                    "CODEX_HOME": "{{runtime_support_dir}}/codex-home"
                },
                "clear_env_keys": [
                    "OPENAI_API_KEY",
                    "OPENAI_BASE_URL",
                    "OPENROUTER_API_KEY",
                ],
            }
        )
    return payload


@_activity.defn(name="provider_profile.list")
async def mock_provider_profile_list_openrouter(request: dict) -> dict:
    """Return managed profiles including openrouter-shaped profiles for Phase 2 tests."""
    payload = {
        "profiles": [
            {
                "profile_id": "test-openrouter-high-priority",
                "runtime_id": request.get("runtime_id", "codex_cli"),
                "provider_id": "openrouter",
                "provider_label": "OpenRouter",
                "credential_source": "secret_ref",
                "runtime_materialization_mode": "composite",
                "default_model": "qwen/qwen3.6-plus",
                "secret_refs": {"provider_api_key": "env://OPENROUTER_API_KEY"},
                "clear_env_keys": [
                    "OPENAI_API_KEY",
                    "OPENAI_BASE_URL",
                    "OPENROUTER_API_KEY",
                ],
                "command_behavior": {"suppress_default_model_flag": True},
                "max_parallel_runs": 2,
                "cooldown_after_429_seconds": 300,
                "rate_limit_policy": "backoff",
                "priority": 150,
                "enabled": True,
            },
            {
                "profile_id": "test-openrouter-low-priority",
                "runtime_id": request.get("runtime_id", "codex_cli"),
                "provider_id": "openrouter",
                "provider_label": "OpenRouter (backup)",
                "credential_source": "secret_ref",
                "runtime_materialization_mode": "composite",
                "default_model": "qwen/qwen3-coder-plus:free",
                "secret_refs": {"provider_api_key": "env://OPENROUTER_API_KEY"},
                "clear_env_keys": ["OPENAI_API_KEY", "OPENROUTER_API_KEY"],
                "command_behavior": {"suppress_default_model_flag": True},
                "max_parallel_runs": 1,
                "cooldown_after_429_seconds": 600,
                "rate_limit_policy": "backoff",
                "priority": 50,
                "enabled": True,
            },
            {
                "profile_id": "test-non-openrouter",
                "runtime_id": request.get("runtime_id", "codex_cli"),
                "provider_id": "openai",
                "provider_label": "OpenAI",
                "credential_source": "secret_ref",
                "runtime_materialization_mode": "api_key_env",
                "default_model": "gpt-4o",
                "secret_refs": {"provider_api_key": "env://OPENAI_API_KEY"},
                "max_parallel_runs": 4,
                "cooldown_after_429_seconds": 900,
                "rate_limit_policy": "backoff",
                "priority": 100,
                "enabled": True,
            },
        ]
    }
    return _complete_openrouter_profile_fixture(payload)

@_activity.defn(name="provider_profile.list")
async def mock_provider_profile_list_openrouter_disabled_high(request: dict) -> dict:
    """Return openrouter profiles with high-priority disabled to test fallback."""
    payload = {
        "profiles": [
            {
                "profile_id": "test-openrouter-high-priority",
                "runtime_id": request.get("runtime_id", "codex_cli"),
                "provider_id": "openrouter",
                "credential_source": "secret_ref",
                "runtime_materialization_mode": "composite",
                "default_model": "qwen/qwen3.6-plus",
                "secret_refs": {"provider_api_key": "env://OPENROUTER_API_KEY"},
                "command_behavior": {"suppress_default_model_flag": True},
                "max_parallel_runs": 2,
                "cooldown_after_429_seconds": 300,
                "rate_limit_policy": "backoff",
                "priority": 150,
                "enabled": False,  # Disabled — should fall back to low priority
            },
            {
                "profile_id": "test-openrouter-low-priority",
                "runtime_id": request.get("runtime_id", "codex_cli"),
                "provider_id": "openrouter",
                "credential_source": "secret_ref",
                "runtime_materialization_mode": "composite",
                "default_model": "qwen/qwen3-coder-plus:free",
                "secret_refs": {"provider_api_key": "env://OPENROUTER_API_KEY"},
                "command_behavior": {"suppress_default_model_flag": True},
                "max_parallel_runs": 1,
                "cooldown_after_429_seconds": 600,
                "rate_limit_policy": "backoff",
                "priority": 50,
                "enabled": True,
            },
        ]
    }
    return _complete_openrouter_profile_fixture(payload)

@pytest.mark.integration
async def test_openrouter_profile_cooldown_attaches_to_profile():
    """Verify that cooldown attaches to the openrouter profile specifically, not all codex_cli runs."""
    async with await WorkflowEnvironment.start_time_skipping() as env:
        test_module = sys.modules[__name__]
        original_mock = test_module.mock_provider_profile_list
        test_module.mock_provider_profile_list = mock_provider_profile_list_openrouter

        try:
            openrouter_activities = [
                mock_publish_artifacts,
                mock_cancel,
                mock_provider_profile_list_openrouter,
                mock_provider_profile_ensure_manager,
                mock_provider_profile_reset_manager,
                mock_agent_runtime_launch,
                mock_agent_runtime_build_launch_context,
                mock_agent_runtime_status,
                mock_agent_runtime_fetch_result,
            ]

            async with Worker(
                env.client,
                task_queue="agent-run-task-queue",
                workflows=[MoonMindAgentRun, MockProviderProfileManager],
                activities=openrouter_activities,
                workflow_runner=UnsandboxedWorkflowRunner(),
            ):
                request = AgentExecutionRequest(
                    agent_kind="managed",
                    agent_id="codex_cli",
                    execution_profile_ref="test-openrouter-high-priority",
                    correlation_id="corr-openrouter-cooldown",
                    idempotency_key="idem-openrouter-cooldown",
                )

                runtime_id = "codex_cli"
                manager_id = f"provider-profile-manager:{runtime_id}"
                manager_handle = await env.client.start_workflow(
                    MockProviderProfileManager.run,
                    {
                        "runtime_id": request.agent_id,
                        "assign_slots": True,
                        "default_profile_id": "test-openrouter-high-priority",
                    },
                    id=manager_id,
                    task_queue="agent-run-task-queue",
                )

                await asyncio.sleep(0.1)

                agent_handle = await env.client.start_workflow(
                    MoonMindAgentRun.run,
                    request,
                    id="test-workflow-openrouter-cooldown",
                    task_queue="agent-run-task-queue",
                )

                await asyncio.sleep(0.5)

                # Simulate cooldown by directly signaling the manager
                # (since the workflow doesn't have a completion_signal with cooldown in tests)
                await manager_handle.signal("report_cooldown", {
                    "profile_id": "test-openrouter-high-priority",
                    "cooldown_seconds": 300,
                })

                await asyncio.sleep(0.3)

                manager_state = await manager_handle.query(MockProviderProfileManager.get_state)

                # Assert cooldown report references the openrouter profile specifically
                assert manager_state["cooldown_reports"], "Expected cooldown report to be recorded"
                last_cooldown = manager_state["cooldown_reports"][-1]
                assert last_cooldown["profile_id"] == "test-openrouter-high-priority", (
                    f"Cooldown should attach to openrouter profile, got: {last_cooldown['profile_id']}"
                )
                assert last_cooldown["cooldown_seconds"] == 300, (
                    f"Expected 300s cooldown, got: {last_cooldown['cooldown_seconds']}"
                )

                # Verify cooldown is tracked against the openrouter profile specifically
                assert "test-openrouter-high-priority" in manager_state["cooldowns"], (
                    f"Cooldown should be tracked for openrouter profile, cooldowns={manager_state['cooldowns']}"
                )

                # Cancel the agent run since it won't complete normally
                await agent_handle.cancel()
        finally:
            test_module.mock_provider_profile_list = original_mock

@pytest.mark.integration
async def test_openrouter_profile_slot_leasing():
    """Verify that slot leasing attaches to the openrouter profile specifically."""
    async with await WorkflowEnvironment.start_time_skipping() as env:
        test_module = sys.modules[__name__]
        original_mock = test_module.mock_provider_profile_list
        test_module.mock_provider_profile_list = mock_provider_profile_list_openrouter

        try:
            openrouter_activities = [
                mock_publish_artifacts,
                mock_cancel,
                mock_provider_profile_list_openrouter,
                mock_provider_profile_ensure_manager,
                mock_provider_profile_reset_manager,
                mock_provider_profile_manager_state,
                mock_agent_runtime_launch,
                mock_agent_runtime_build_launch_context,
                mock_agent_runtime_status,
                mock_agent_runtime_fetch_result,
            ]

            async with (
                Worker(
                    env.client,
                    task_queue="agent-run-task-queue",
                    workflows=[MoonMindAgentRun, MockProviderProfileManager],
                    activities=openrouter_activities,
                    workflow_runner=UnsandboxedWorkflowRunner(),
                ),
                Worker(
                    env.client,
                    task_queue=DEFAULT_ACTIVITY_CATALOG.resolve_activity(
                        "provider_profile.list"
                    ).task_queue,
                    activities=openrouter_activities,
                ),
                Worker(
                    env.client,
                    task_queue=DEFAULT_ACTIVITY_CATALOG.resolve_activity(
                        "agent_runtime.launch"
                    ).task_queue,
                    activities=openrouter_activities,
                ),
                Worker(
                    env.client,
                    task_queue=DEFAULT_ACTIVITY_CATALOG.resolve_activity(
                        "agent_runtime.cancel"
                    ).task_queue,
                    activities=[mock_cancel],
                ),
            ):
                request = AgentExecutionRequest(
                    agent_kind="managed",
                    agent_id="codex_cli",
                    execution_profile_ref="test-openrouter-high-priority",
                    correlation_id="corr-openrouter-slot",
                    idempotency_key="idem-openrouter-slot",
                )

                runtime_id = "codex_cli"
                manager_id = f"provider-profile-manager:{runtime_id}"
                manager_handle = await env.client.start_workflow(
                    MockProviderProfileManager.run,
                    {
                        "runtime_id": request.agent_id,
                        "assign_slots": True,
                        "default_profile_id": "test-openrouter-high-priority",
                    },
                    id=manager_id,
                    task_queue="agent-run-task-queue",
                )

                await asyncio.sleep(0.1)

                agent_handle = await env.client.start_workflow(
                    MoonMindAgentRun.run,
                    request,
                    id="test-workflow-openrouter-slot",
                    task_queue="agent-run-task-queue",
                )

                await asyncio.sleep(0.5)

                manager_state = await manager_handle.query(MockProviderProfileManager.get_state)

                # Assert slot is leased against the openrouter profile specifically
                assert "test-openrouter-high-priority" in manager_state["leases"], (
                    f"Expected slot to be leased for openrouter profile, leases={manager_state['leases']}"
                )
                assert manager_state["leases"]["test-openrouter-high-priority"] == "test-workflow-openrouter-slot", (
                    "Lease should be held by the correct workflow"
                )

                # Release the slot manually to simulate completion
                await manager_handle.signal("release_slot", {"requester_workflow_id": "test-workflow-openrouter-slot"})
                await asyncio.sleep(0.3)

                manager_state_after = await manager_handle.query(MockProviderProfileManager.get_state)

                # Slot should be released
                assert "test-openrouter-high-priority" not in manager_state_after.get("leases", {}), (
                    f"Slot should be released, leases={manager_state_after['leases']}"
                )

                # Cancel the agent run
                await agent_handle.cancel()
        finally:
            test_module.mock_provider_profile_list = original_mock

@pytest.mark.integration
async def test_openrouter_profile_cancellation_releases_slot():
    """Verify that cancellation releases the openrouter profile slot lease."""
    async with await WorkflowEnvironment.start_time_skipping() as env:
        test_module = sys.modules[__name__]
        original_mock = test_module.mock_provider_profile_list
        test_module.mock_provider_profile_list = mock_provider_profile_list_openrouter

        try:
            openrouter_activities = [
                mock_publish_artifacts,
                mock_cancel,
                mock_provider_profile_list_openrouter,
                mock_provider_profile_ensure_manager,
                mock_provider_profile_reset_manager,
                mock_provider_profile_manager_state,
                mock_agent_runtime_launch,
                mock_agent_runtime_build_launch_context,
                mock_agent_runtime_status,
                mock_agent_runtime_fetch_result,
            ]

            async with (
                Worker(
                    env.client,
                    task_queue="agent-run-task-queue",
                    workflows=[MoonMindAgentRun, MockProviderProfileManager],
                    activities=openrouter_activities,
                    workflow_runner=UnsandboxedWorkflowRunner(),
                ),
                Worker(
                    env.client,
                    task_queue=DEFAULT_ACTIVITY_CATALOG.resolve_activity(
                        "provider_profile.list"
                    ).task_queue,
                    activities=openrouter_activities,
                ),
                Worker(
                    env.client,
                    task_queue=DEFAULT_ACTIVITY_CATALOG.resolve_activity(
                        "agent_runtime.launch"
                    ).task_queue,
                    activities=openrouter_activities,
                ),
                Worker(
                    env.client,
                    task_queue=DEFAULT_ACTIVITY_CATALOG.resolve_activity(
                        "agent_runtime.cancel"
                    ).task_queue,
                    activities=[mock_cancel],
                ),
            ):
                request = AgentExecutionRequest(
                    agent_kind="managed",
                    agent_id="codex_cli",
                    execution_profile_ref="test-openrouter-high-priority",
                    correlation_id="corr-openrouter-cancel",
                    idempotency_key="idem-openrouter-cancel",
                )

                runtime_id = "codex_cli"
                manager_id = f"provider-profile-manager:{runtime_id}"
                manager_handle = await env.client.start_workflow(
                    MockProviderProfileManager.run,
                    {
                        "runtime_id": request.agent_id,
                        "assign_slots": True,
                        "default_profile_id": "test-openrouter-high-priority",
                    },
                    id=manager_id,
                    task_queue="agent-run-task-queue",
                )

                await asyncio.sleep(0.1)

                agent_handle = await env.client.start_workflow(
                    MoonMindAgentRun.run,
                    request,
                    id="test-workflow-openrouter-cancel",
                    task_queue="agent-run-task-queue",
                )

                # Wait for the actual lease instead of assuming one polling
                # interval was sufficient on a loaded CI runner.
                for _ in range(60):
                    manager_state_before = await manager_handle.query(
                        MockProviderProfileManager.get_state
                    )
                    if "test-openrouter-high-priority" in manager_state_before.get(
                        "leases", {}
                    ):
                        break
                    await asyncio.sleep(0.1)
                assert "test-openrouter-high-priority" in manager_state_before.get("leases", {}), (
                    f"Expected slot leased before cancellation, leases={manager_state_before['leases']}"
                )

                # Cancel the workflow
                await agent_handle.cancel()
                with pytest.raises(WorkflowFailureError):
                    await asyncio.wait_for(agent_handle.result(), timeout=15)

                # A failed manager query is unavailable evidence, never proof
                # of release. Observe its real state through bounded polling.
                for _ in range(60):
                    manager_state_after = await manager_handle.query(MockProviderProfileManager.get_state)
                    if (
                        manager_state_after.get("leases", {}).get(
                            "test-openrouter-high-priority"
                        )
                        != "test-workflow-openrouter-cancel"
                    ):
                        break
                    await asyncio.sleep(0.1)

                assert "test-openrouter-high-priority" not in manager_state_after.get("leases", {}) or \
                       manager_state_after.get("leases", {}).get("test-openrouter-high-priority") != "test-workflow-openrouter-cancel", (
                    f"Slot should be released after cancellation, leases={manager_state_after.get('leases', {})}"
                )
        finally:
            test_module.mock_provider_profile_list = original_mock

@pytest.mark.integration
async def test_profile_selector_provider_id_routes_to_openrouter():
    """Verify that profile_selector.provider_id='openrouter' resolves to the correct profile."""
    async with await WorkflowEnvironment.start_time_skipping() as env:
        test_module = sys.modules[__name__]
        original_mock = test_module.mock_provider_profile_list
        test_module.mock_provider_profile_list = mock_provider_profile_list_openrouter

        try:
            # The test verifies that when the adapter resolves profiles with provider_id=openrouter,
            # it selects the highest-priority enabled profile.
            # This is tested at the mock provider list level — the activity returns the correct profiles.
            # The actual routing logic is tested in unit tests; this verifies the integration boundary.

            openrouter_activities = [
                mock_publish_artifacts,
                mock_cancel,
                mock_provider_profile_list_openrouter,
                mock_provider_profile_ensure_manager,
                mock_provider_profile_reset_manager,
                mock_agent_runtime_launch,
                mock_agent_runtime_build_launch_context,
                mock_agent_runtime_status,
                mock_agent_runtime_fetch_result,
            ]

            async with (
                Worker(
                    env.client,
                    task_queue="agent-run-task-queue",
                    workflows=[MoonMindAgentRun, MockProviderProfileManager],
                    activities=openrouter_activities,
                    workflow_runner=UnsandboxedWorkflowRunner(),
                ),
                Worker(
                    env.client,
                    task_queue=DEFAULT_ACTIVITY_CATALOG.resolve_activity(
                        "provider_profile.list"
                    ).task_queue,
                    activities=openrouter_activities,
                ),
                Worker(
                    env.client,
                    task_queue=DEFAULT_ACTIVITY_CATALOG.resolve_activity(
                        "agent_runtime.launch"
                    ).task_queue,
                    activities=openrouter_activities,
                ),
                Worker(
                    env.client,
                    task_queue=DEFAULT_ACTIVITY_CATALOG.resolve_activity(
                        "agent_runtime.cancel"
                    ).task_queue,
                    activities=openrouter_activities,
                ),
            ):
                # Test: profile_selector-based routing to openrouter (no explicit profile ref)
                request = AgentExecutionRequest(
                    agent_kind="managed",
                    agent_id="codex_cli",
                    execution_profile_ref="auto",
                    profile_selector=ProfileSelector(provider_id="openrouter"),
                    correlation_id="corr-openrouter-routing",
                    idempotency_key="idem-openrouter-routing",
                )

                runtime_id = "codex_cli"
                manager_id = f"provider-profile-manager:{runtime_id}"
                manager_handle = await env.client.start_workflow(
                    MockProviderProfileManager.run,
                    {
                        "runtime_id": request.agent_id,
                        "assign_slots": True,
                        "default_profile_id": "test-openrouter-high-priority",
                        "selector_provider_map": {
                            "openrouter": "test-openrouter-high-priority"
                        },
                    },
                    id=manager_id,
                    task_queue="agent-run-task-queue",
                )

                await asyncio.sleep(0.1)

                agent_handle = await env.client.start_workflow(
                    MoonMindAgentRun.run,
                    request,
                    id="test-workflow-openrouter-routing",
                    task_queue="agent-run-task-queue",
                )

                await asyncio.sleep(0.5)

                manager_state = await manager_handle.query(MockProviderProfileManager.get_state)

                # The manager should have resolved to the high-priority openrouter profile
                assert "test-openrouter-high-priority" in manager_state.get("resolved_profiles", []), (
                    f"Expected routing to resolve to high-priority openrouter profile, resolved={manager_state['resolved_profiles']}"
                )

                # Cancel the run
                await agent_handle.cancel()
        finally:
            test_module.mock_provider_profile_list = original_mock

@pytest.mark.integration
async def test_profile_selector_falls_back_to_lower_priority_when_high_disabled():
    """Verify that when high-priority openrouter profile is disabled, routing falls back to lower priority."""
    async with await WorkflowEnvironment.start_time_skipping() as env:
        test_module = sys.modules[__name__]
        original_mock = test_module.mock_provider_profile_list
        test_module.mock_provider_profile_list = mock_provider_profile_list_openrouter_disabled_high

        try:
            openrouter_activities = [
                mock_publish_artifacts,
                mock_cancel,
                mock_provider_profile_list_openrouter_disabled_high,
                mock_provider_profile_ensure_manager,
                mock_provider_profile_reset_manager,
                mock_agent_runtime_launch,
                mock_agent_runtime_build_launch_context,
                mock_agent_runtime_status,
                mock_agent_runtime_fetch_result,
            ]

            async with (
                Worker(
                    env.client,
                    task_queue="agent-run-task-queue",
                    workflows=[MoonMindAgentRun, MockProviderProfileManager],
                    activities=openrouter_activities,
                    workflow_runner=UnsandboxedWorkflowRunner(),
                ),
                Worker(
                    env.client,
                    task_queue=DEFAULT_ACTIVITY_CATALOG.resolve_activity(
                        "provider_profile.list"
                    ).task_queue,
                    activities=openrouter_activities,
                ),
                Worker(
                    env.client,
                    task_queue=DEFAULT_ACTIVITY_CATALOG.resolve_activity(
                        "agent_runtime.launch"
                    ).task_queue,
                    activities=openrouter_activities,
                ),
                Worker(
                    env.client,
                    task_queue=DEFAULT_ACTIVITY_CATALOG.resolve_activity(
                        "agent_runtime.cancel"
                    ).task_queue,
                    activities=openrouter_activities,
                ),
            ):
                # Test: profile_selector-based routing — when high-priority openrouter is disabled,
                # the adapter should fall back to the lower-priority enabled openrouter profile.
                request = AgentExecutionRequest(
                    agent_kind="managed",
                    agent_id="codex_cli",
                    execution_profile_ref="auto",
                    profile_selector=ProfileSelector(provider_id="openrouter"),
                    correlation_id="corr-openrouter-fallback",
                    idempotency_key="idem-openrouter-fallback",
                )

                runtime_id = "codex_cli"
                manager_id = f"provider-profile-manager:{runtime_id}"
                manager_handle = await env.client.start_workflow(
                    MockProviderProfileManager.run,
                    {
                        "runtime_id": request.agent_id,
                        "assign_slots": True,
                        "default_profile_id": "test-openrouter-low-priority",
                        "selector_provider_map": {
                            "openrouter": "test-openrouter-low-priority"
                        },
                    },
                    id=manager_id,
                    task_queue="agent-run-task-queue",
                )

                await asyncio.sleep(0.1)

                agent_handle = await env.client.start_workflow(
                    MoonMindAgentRun.run,
                    request,
                    id="test-workflow-openrouter-fallback",
                    task_queue="agent-run-task-queue",
                )

                await asyncio.sleep(0.5)

                manager_state = await manager_handle.query(
                    MockProviderProfileManager.get_state
                )

                # The manager should have resolved to the low-priority profile
                assert "test-openrouter-low-priority" in manager_state.get(
                    "resolved_profiles", []
                ), f"Expected routing to resolve to low-priority profile when high is disabled, resolved={manager_state['resolved_profiles']}"

                # Cancel the run
                await agent_handle.cancel()
        finally:
            test_module.mock_provider_profile_list = original_mock


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "removed_runtime", ["codex_cloud", "jules", "jules_api", "auto"]
)
async def test_removed_external_agent_fails_without_registered_cloud_activities(
    removed_runtime,
):
    """Retired targets and the planning-time ``auto`` sentinel stop before capacity."""
    from temporalio.client import WorkflowFailureError
    from uuid import uuid4
    from temporalio.api.enums.v1 import EventType

    request = AgentExecutionRequest(
        agentKind="external",
        agentId=removed_runtime,
        executionProfileRef="saved-cloud-profile",
        correlationId="original-cloud-correlation",
        idempotencyKey="original-cloud-request",
        inputRefs=["saved-input"],
        parameters={"model": "saved-model", "effort": "high"},
    )
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(
            env.client,
            task_queue="removed-target-test",
            workflows=[MoonMindAgentRun],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                MoonMindAgentRun.run,
                request,
                id=f"removed-target-{uuid4()}",
                task_queue="removed-target-test",
            )
            with pytest.raises(WorkflowFailureError) as error:
                await asyncio.wait_for(handle.result(), timeout=15)
            assert error.value.cause.non_retryable
            history = await handle.fetch_history()
            assert not any(
                event.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED
                for event in history.events
            )
            started = history.events[0].workflow_execution_started_event_attributes
            decoded = (
                await env.client.data_converter.decode(
                    started.input.payloads, [AgentExecutionRequest]
                )
            )[0]
            assert decoded.model_dump() == request.model_dump()
    await Replayer(
        workflows=[MoonMindAgentRun], workflow_runner=UnsandboxedWorkflowRunner()
    ).replay_workflow(history)
