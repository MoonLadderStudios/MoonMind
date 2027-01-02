"""Lease-scoped capability construction for generic Omnigent hosts."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from moonmind.config.container_backend_settings import (
    PYTHON_TEST_MEMORY_ENV_KEY,
    ContainerBackendConfigError,
    configured_python_test_memory_mib,
)
from moonmind.omnigent.harness_platform.execution_plan import (
    OmnigentExecutionPlanEnvelope,
)
from moonmind.omnigent.harness_platform.failures import (
    HarnessPlatformError,
    HarnessPlatformFailure,
)
from moonmind.omnigent.harness_platform.host_classes import LaunchPolicy
from moonmind.omnigent.host_services.project_environment import (
    deployment_project_environment,
)
from moonmind.omnigent.workspace_intent import (
    authored_connection_ref,
    authored_required_capabilities,
)
from moonmind.schemas.agent_runtime_models import AgentExecutionRequest
from moonmind.schemas.container_job_models import OwnerIdentity
from moonmind.schemas.workspace_locator_models import SandboxWorkspaceLocator
from moonmind.security.container_job_capabilities import (
    ContainerJobCapabilityError,
    assessment_scope_from_policy,
    mint_container_job_session_capability,
)
from moonmind.security.execution_fanout_capabilities import (
    EXECUTION_FANOUT_REQUIRED_CAPABILITY,
    ExecutionFanoutCapabilityError,
    mint_execution_fanout_capability,
    require_execution_fanout_authorization,
    step_policy_is_assessment_scoped,
)
from moonmind.security.mcp_tool_capabilities import (
    JIRA_TOOLS_PURPOSE,
    REVIEW_TOOLS_PURPOSE,
    mint_mcp_tool_capability,
    requires_jira_tools,
)


class OmnigentRuntimeEnvironmentService:
    """Mint only capabilities authorized for one immutable host lease."""

    def __init__(self, *, moonmind_url: str, signing_secret: str) -> None:
        self._moonmind_url = moonmind_url.strip()
        self._signing_secret = signing_secret

    @staticmethod
    def _execution_fanout_authorization(
        request: AgentExecutionRequest,
    ) -> Mapping[str, Any] | None:
        step_execution = request.step_execution
        if step_execution is None:
            return None
        policy = step_execution.skill_source_policy
        if "executionFanout" not in policy:
            return None
        evidence = policy.get("executionFanout")
        if not isinstance(evidence, Mapping):
            raise HarnessPlatformError(
                "execution fan-out authorization evidence is malformed",
                code="authorization_denied",
            )
        return evidence

    def build(
        self,
        *,
        request: AgentExecutionRequest,
        plan: OmnigentExecutionPlanEnvelope,
        host_lease_ref: str,
        launch_policy: LaunchPolicy,
        workspace_attachment: Mapping[str, Any] | None = None,
    ) -> Mapping[str, str]:
        return self.mint(
            request=request,
            plan=plan,
            host_lease_ref=host_lease_ref,
            capability_lifetime_seconds=int(launch_policy.limits["timeoutSeconds"]),
            workspace_attachment=workspace_attachment,
        )

    def mint(
        self,
        *,
        request: AgentExecutionRequest,
        plan: OmnigentExecutionPlanEnvelope,
        host_lease_ref: str,
        capability_lifetime_seconds: int,
        workspace_attachment: Mapping[str, Any] | None = None,
    ) -> Mapping[str, str]:
        """Mint the lease-scoped environment; renewal re-mints the same scope."""

        required_capabilities = authored_required_capabilities(request)
        needs_fanout = EXECUTION_FANOUT_REQUIRED_CAPABILITY in required_capabilities
        needs_containers = "docker" in required_capabilities
        needs_jira_tools = requires_jira_tools(required_capabilities)
        needs_review_tools = request.parameters.get("reviewOutput") is True
        context_environment = {}
        if (
            request.step_execution is not None
            and request.step_execution.runtime_session_context is not None
            and plan.payload.harnessId == "codex-native"
        ):
            context_environment["MOONMIND_CODEX_REQUIRE_CONTEXT"] = "1"
        if not any((needs_fanout, needs_containers, needs_jira_tools, needs_review_tools)):
            return {**deployment_project_environment(), **context_environment}
        try:
            require_execution_fanout_authorization(
                required_capabilities,
                self._execution_fanout_authorization(request),
                assessment_scoped=request.step_execution is not None
                and step_policy_is_assessment_scoped(
                    request.step_execution.skill_source_policy
                ),
            )
        except ExecutionFanoutCapabilityError as exc:
            raise HarnessPlatformError(str(exc), code="authorization_denied") from exc
        step_execution = request.step_execution
        workflow_id = (
            str(step_execution.workflow_id or "").strip()
            if step_execution is not None
            else str(request.correlation_id or "").strip()
        )
        step_execution_id = (
            str(step_execution.step_execution_id or "").strip()
            if step_execution is not None
            else str(request.correlation_id or "").strip()
        )
        runtime_id = str(plan.payload.harnessId or "").strip()
        if (
            not workflow_id
            or not step_execution_id
            or not runtime_id
            or not self._moonmind_url
        ):
            raise HarnessPlatformError(
                "runtime capability identity is incomplete",
                code=HarnessPlatformFailure.OMNIGENT_HOST_LAUNCH_FAILED,
            )
        environment = {
            **deployment_project_environment(),
            "MOONMIND_URL": self._moonmind_url,
            "MOONMIND_AGENT_RUN_ID": step_execution_id,
            "MOONMIND_TASK_WORKFLOW_ID": workflow_id,
            "MOONMIND_STEP_ID": step_execution_id,
            "MOONMIND_RUNTIME_ID": runtime_id,
        }
        if needs_containers:
            try:
                locator = SandboxWorkspaceLocator.model_validate(
                    (request.workspace_spec or {}).get("workspaceLocator")
                )
            except ValueError as exc:
                raise HarnessPlatformError(
                    "container jobs require an authoritative sandbox workspace locator",
                    code=HarnessPlatformFailure.OMNIGENT_HOST_LAUNCH_FAILED,
                ) from exc
            access_mode = (workspace_attachment or {}).get("accessMode")
            if not isinstance(access_mode, str) or access_mode not in {
                "read-only",
                "read-write",
            }:
                raise HarnessPlatformError(
                    "container jobs require authoritative workspace access mode",
                    code=HarnessPlatformFailure.OMNIGENT_HOST_LAUNCH_FAILED,
                )
            try:
                assessment_scope = assessment_scope_from_policy(
                    step_execution.skill_source_policy
                    if step_execution is not None
                    else None
                )
            except ContainerJobCapabilityError as exc:
                raise HarnessPlatformError(
                    str(exc), code="authorization_denied"
                ) from exc
            environment.update(
                {
                    "MOONMIND_CONTAINER_JOBS_MCP_URL": self._moonmind_url.rstrip("/")
                    + "/mcp/container",
                    "MOONMIND_CONTAINER_JOBS_BEARER_TOKEN": mint_container_job_session_capability(
                        secret=self._signing_secret,
                        owner=OwnerIdentity(
                            principalId=step_execution_id, principalType="service"
                        ),
                        agent_run_id=step_execution_id,
                        workflow_id=workflow_id,
                        step_id=step_execution_id,
                        session_id=host_lease_ref,
                        runtime_id=runtime_id,
                        source_kind="omnigent",
                        workspace_kind="sandbox",
                        workspace_id=locator.workspace_id,
                        workspace_relative_path=locator.relative_path,
                        workspace_read_only=access_mode == "read-only",
                        assessment_scope=assessment_scope,
                        lifetime_seconds=capability_lifetime_seconds,
                    ),
                    "MOONMIND_CONTAINER_JOBS_SOURCE_KIND": "omnigent",
                    "MOONMIND_CONTAINER_JOBS_SESSION_ID": host_lease_ref,
                    "MOONMIND_CONTAINER_JOBS_WORKSPACE_KIND": "sandbox",
                    "MOONMIND_CONTAINER_JOBS_WORKSPACE_ID": locator.workspace_id,
                    "MOONMIND_CONTAINER_JOBS_WORKSPACE_RELATIVE_PATH": locator.relative_path,
                }
            )
            try:
                python_test_memory_mib = configured_python_test_memory_mib()
            except ContainerBackendConfigError as exc:
                raise HarnessPlatformError(
                    str(exc),
                    code=HarnessPlatformFailure.OMNIGENT_HOST_LAUNCH_FAILED,
                ) from exc
            if python_test_memory_mib is not None:
                # The built-in test submitters inside the host read this to
                # size their request; unset leaves their 4096 MiB default.
                environment[PYTHON_TEST_MEMORY_ENV_KEY] = str(python_test_memory_mib)
        if needs_fanout:
            environment["MOONMIND_EXECUTION_FANOUT_BEARER_TOKEN"] = (
                mint_execution_fanout_capability(
                    secret=self._signing_secret,
                    parent_workflow_id=workflow_id,
                    agent_run_id=step_execution_id,
                    step_id=step_execution_id,
                    session_id=host_lease_ref,
                    runtime_id=runtime_id,
                    source_kind="omnigent",
                    lifetime_seconds=capability_lifetime_seconds,
                )
            )
        if needs_jira_tools:
            environment["MOONMIND_MCP_TOOLS_BEARER_TOKEN"] = mint_mcp_tool_capability(
                secret=self._signing_secret,
                purpose=JIRA_TOOLS_PURPOSE,
                workflow_id=workflow_id,
                agent_run_id=step_execution_id,
                step_id=step_execution_id,
                session_id=host_lease_ref,
                runtime_id=runtime_id,
                source_kind="omnigent",
                lifetime_seconds=capability_lifetime_seconds,
            )
        if needs_review_tools:
            environment["MOONMIND_REVIEW_TOOLS_BEARER_TOKEN"] = mint_mcp_tool_capability(
                secret=self._signing_secret,
                purpose=REVIEW_TOOLS_PURPOSE,
                workflow_id=workflow_id,
                agent_run_id=step_execution_id,
                step_id=step_execution_id,
                session_id=host_lease_ref,
                runtime_id=runtime_id,
                source_kind="omnigent",
                lifetime_seconds=capability_lifetime_seconds,
            )
        repository_connection_ref = authored_connection_ref(request)
        if repository_connection_ref:
            environment["MOONMIND_REPOSITORY_CONNECTION_REF"] = (
                repository_connection_ref
            )
        return {**environment, **context_environment}


__all__ = ["OmnigentRuntimeEnvironmentService"]
