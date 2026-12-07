from __future__ import annotations

import pytest

from moonmind.workflows.skills.artifact_store import InMemoryArtifactStore
from moonmind.workflows.skills.deployment_tools import (
    DEPLOYMENT_UPDATE_TOOL_NAME,
    OPS_DIAGNOSE_STACK_TOOL_NAME,
    RELEASE_SUPERVISION_MAX_ATTEMPTS,
    build_deployment_update_tool_definition_payload,
    build_ops_diagnose_stack_tool_definition_payload,
)
from moonmind.workflows.skills.plan_validation import (
    PlanValidationError,
    validate_plan_payload,
)
from moonmind.workflows.skills.tool_plan_contracts import (
    ContractValidationError,
    parse_tool_definition,
)
from moonmind.workflows.skills.tool_registry import create_registry_snapshot


def _snapshot():
    return create_registry_snapshot(
        skills=(
            parse_tool_definition(build_deployment_update_tool_definition_payload()),
        ),
        artifact_store=InMemoryArtifactStore(),
    )


def _valid_plan_payload(snapshot) -> dict[str, object]:
    return {
        "plan_version": "1.0",
        "metadata": {
            "title": "MM-519 deployment update tool contract validation",
            "created_at": "2026-04-25T00:00:00Z",
            "registry_snapshot": {
                "digest": snapshot.digest,
                "artifact_ref": snapshot.artifact_ref,
            },
        },
        "policy": {"failure_mode": "FAIL_FAST", "max_concurrency": 1},
        "nodes": [
            {
                "id": "update-moonmind-deployment",
                "tool": {
                    "type": "skill",
                    "name": DEPLOYMENT_UPDATE_TOOL_NAME,
                },
                "inputs": {
                    "stack": "moonmind",
                    "image": {
                        "repository": "ghcr.io/moonladderstudios/moonmind",
                        "reference": "20260425.1234",
                        "resolvedDigest": "sha256:" + "a" * 64,
                    },
                    "mode": "changed_services",
                    "removeOrphans": True,
                    "wait": True,
                    "runSmokeCheck": True,
                    "pauseWork": False,
                    "pruneOldImages": False,
                    "reason": "Update to the latest tested MoonMind build",
                },
            }
        ],
        "edges": [],
    }


def test_deployment_update_tool_definition_matches_mm519_contract() -> None:
    definition = parse_tool_definition(
        build_deployment_update_tool_definition_payload()
    )

    assert definition.name == DEPLOYMENT_UPDATE_TOOL_NAME
    assert definition.executor.activity_type == "mm.tool.execute"
    assert definition.executor.selector_mode == "by_capability"
    assert definition.required_capabilities == (
        "deployment_control",
        "docker_admin",
    )
    assert definition.allowed_roles == ("admin",)
    assert definition.ops_runtime is not None
    raw_payload = build_deployment_update_tool_definition_payload()
    assert raw_payload["security"]["opsRuntime"] == {
        "kind": "MoonMindOpsRuntime",
        "name": "docker-admin-runtime",
        "purpose": "moonmind-application-operations",
        "backend": "docker",
        "exposedToManagedAgents": False,
        "allowedOperations": [
            "status",
            "deploy",
            "restart",
            "rollback",
            "imageRefresh",
            "logs",
        ],
        "dockerBackend": {
            "hostDockerAccess": True,
            "component": "moonmind-ops-runner",
        },
    }
    assert definition.to_payload()["security"]["opsRuntime"] == raw_payload[
        "security"
    ]["opsRuntime"]
    # The controller operation outlives its observing Activity, so the attempt
    # budget is derived from the release budget rather than pinned here. See
    # test_deployment_update_policy_reattaches_across_worker_replacement.
    assert definition.policies.retries.max_attempts == RELEASE_SUPERVISION_MAX_ATTEMPTS
    assert definition.policies.retries.non_retryable_error_codes == (
        "INVALID_INPUT",
        "PERMISSION_DENIED",
        "POLICY_VIOLATION",
        "DEPLOYMENT_LOCKED",
    )

    input_schema = definition.input_schema
    assert input_schema["required"] == ["stack", "image"]
    assert input_schema["additionalProperties"] is False
    assert input_schema["properties"]["stack"]["enum"] == ["moonmind"]
    assert input_schema["properties"]["mode"]["enum"] == [
        "changed_services",
        "force_recreate",
    ]
    image_schema = input_schema["properties"]["image"]
    assert image_schema["required"] == ["repository", "reference"]
    assert image_schema["additionalProperties"] is False
    assert "resolvedDigest" in image_schema["properties"]

    output_schema = definition.output_schema
    assert output_schema["required"] == [
        "status",
        "stack",
        "requestedImage",
        "updatedServices",
        "runningServices",
    ]
    assert output_schema["properties"]["status"]["enum"] == [
        "SUCCEEDED",
        "FAILED",
        "PARTIALLY_VERIFIED",
    ]
    assert "verificationArtifactRef" in output_schema["properties"]
    assert "audit" in output_schema["properties"]


def test_ops_diagnose_stack_tool_definition_matches_mm925_contract() -> None:
    definition = parse_tool_definition(
        build_ops_diagnose_stack_tool_definition_payload()
    )

    assert definition.name == OPS_DIAGNOSE_STACK_TOOL_NAME
    assert definition.executor.activity_type == "mm.tool.execute"
    assert definition.executor.selector_mode == "by_capability"
    assert definition.required_capabilities == (
        "deployment_control",
        "docker_admin",
    )
    assert definition.allowed_roles == ("admin",)
    assert definition.ops_runtime is not None
    raw_payload = build_ops_diagnose_stack_tool_definition_payload()
    assert raw_payload["security"]["remediationPolicyRequired"] is True
    assert raw_payload["security"]["exposedToManagedAgents"] is False
    assert raw_payload["security"]["opsRuntime"] == {
        "kind": "MoonMindOpsRuntime",
        "name": "docker-admin-runtime",
        "purpose": "moonmind-application-operations",
        "backend": "docker",
        "exposedToManagedAgents": False,
        "allowedOperations": ["status", "logs"],
        "dockerBackend": {
            "hostDockerAccess": True,
            "component": "moonmind-ops-runner",
        },
    }
    assert definition.policies.retries.max_attempts == 1
    assert definition.policies.retries.non_retryable_error_codes == (
        "INVALID_INPUT",
        "PERMISSION_DENIED",
        "POLICY_VIOLATION",
    )

    input_schema = definition.input_schema
    assert input_schema["required"] == ["stack", "reason"]
    assert input_schema["additionalProperties"] is False
    assert input_schema["properties"]["stack"]["enum"] == ["moonmind"]
    assert input_schema["properties"]["tailLines"]["minimum"] == 50
    assert input_schema["properties"]["tailLines"]["maximum"] == 1000
    assert "command" not in input_schema["properties"]
    assert "hostPath" not in input_schema["properties"]
    assert input_schema["properties"]["include"]["items"]["enum"] == [
        "compose_ps",
        "compose_images",
        "container_health",
        "container_inspect_summary",
        "recent_logs",
        "api_health",
        "worker_health",
        "temporal_connectivity",
        "artifact_store_health",
        "disk_memory_cpu",
    ]

    output_schema = definition.output_schema
    assert output_schema["required"] == [
        "status",
        "stack",
        "summary",
        "findings",
        "artifactRefs",
    ]
    assert output_schema["properties"]["status"]["enum"] == [
        "SUCCEEDED",
        "FAILED",
        "PARTIALLY_VERIFIED",
    ]


@pytest.mark.parametrize("stack", ["other", "", "default"])
def test_ops_diagnose_stack_plan_rejects_unknown_stack(stack: str) -> None:
    snapshot = create_registry_snapshot(
        skills=(
            parse_tool_definition(build_ops_diagnose_stack_tool_definition_payload()),
        ),
        artifact_store=InMemoryArtifactStore(),
    )
    payload = _valid_plan_payload(snapshot)
    payload["nodes"][0]["tool"]["name"] = OPS_DIAGNOSE_STACK_TOOL_NAME
    payload["nodes"][0]["inputs"] = {
        "stack": stack,
        "reason": "MM-925 diagnosis",
    }

    with pytest.raises(PlanValidationError):
        validate_plan_payload(payload=payload, registry_snapshot=snapshot)


def test_ops_diagnose_stack_plan_rejects_unknown_include_value() -> None:
    snapshot = create_registry_snapshot(
        skills=(
            parse_tool_definition(build_ops_diagnose_stack_tool_definition_payload()),
        ),
        artifact_store=InMemoryArtifactStore(),
    )
    payload = _valid_plan_payload(snapshot)
    payload["nodes"][0]["tool"]["name"] = OPS_DIAGNOSE_STACK_TOOL_NAME
    payload["nodes"][0]["inputs"] = {
        "stack": "moonmind",
        "reason": "MM-925 diagnosis",
        "include": ["compose_ps", "raw_docker"],
    }

    with pytest.raises(PlanValidationError):
        validate_plan_payload(payload=payload, registry_snapshot=snapshot)


@pytest.mark.parametrize("field", ["command", "dockerCommand", "hostPath", "path"])
def test_ops_diagnose_stack_plan_rejects_arbitrary_command_inputs(
    field: str,
) -> None:
    snapshot = create_registry_snapshot(
        skills=(
            parse_tool_definition(build_ops_diagnose_stack_tool_definition_payload()),
        ),
        artifact_store=InMemoryArtifactStore(),
    )
    payload = _valid_plan_payload(snapshot)
    payload["nodes"][0]["tool"]["name"] = OPS_DIAGNOSE_STACK_TOOL_NAME
    payload["nodes"][0]["inputs"] = {
        "stack": "moonmind",
        "reason": "MM-925 diagnosis",
        field: "docker ps",
    }

    with pytest.raises(PlanValidationError, match=f"Unexpected field '{field}'"):
        validate_plan_payload(payload=payload, registry_snapshot=snapshot)


def test_deployment_update_tool_definition_rejects_agent_exposed_ops_runtime() -> None:
    payload = build_deployment_update_tool_definition_payload()
    payload["security"]["opsRuntime"]["exposedToManagedAgents"] = True

    with pytest.raises(ContractValidationError, match="exposedToManagedAgents"):
        parse_tool_definition(payload)


def test_representative_deployment_update_plan_validates_against_registry_snapshot(
) -> None:
    snapshot = _snapshot()
    validated = validate_plan_payload(
        payload=_valid_plan_payload(snapshot),
        registry_snapshot=snapshot,
    )

    assert validated.topological_order == ("update-moonmind-deployment",)
    node = validated.plan.nodes[0]
    assert node.skill_name == DEPLOYMENT_UPDATE_TOOL_NAME


@pytest.mark.parametrize(
    "field",
    ["command", "composeFile", "hostPath", "updaterRunnerImage"],
)
def test_deployment_update_plan_rejects_shell_path_and_runner_overrides(
    field: str,
) -> None:
    snapshot = _snapshot()
    payload = _valid_plan_payload(snapshot)
    payload["nodes"][0]["inputs"][field] = "docker compose up"

    with pytest.raises(PlanValidationError, match=f"Unexpected field '{field}'"):
        validate_plan_payload(payload=payload, registry_snapshot=snapshot)


def test_deployment_observer_detects_loss_without_shortening_pull_budget() -> None:
    from moonmind.workflows.temporal.activity_catalog import (
        build_default_activity_catalog,
    )
    from moonmind.workflows.temporal.workflows.run import MoonMindRunWorkflow

    payload = build_deployment_update_tool_definition_payload()
    definition = parse_tool_definition(payload)
    # Persisting/reloading the registry must retain the liveness policy.
    restored = parse_tool_definition(definition.to_payload())
    route = build_default_activity_catalog().resolve_skill(restored)
    assert route.heartbeat_required
    assert 0 < route.timeouts.heartbeat_timeout_seconds <= 60
    assert route.timeouts.start_to_close_seconds >= 1200
    kwargs = MoonMindRunWorkflow()._execute_kwargs_for_route(route)
    assert kwargs["heartbeat_timeout"].total_seconds() <= 60


@pytest.mark.parametrize("heartbeat", [0, -1])
def test_tool_policy_rejects_nonpositive_heartbeat(heartbeat) -> None:
    payload = build_deployment_update_tool_definition_payload()
    payload["policies"]["timeouts"]["heartbeat_timeout_seconds"] = heartbeat
    with pytest.raises(ContractValidationError, match="heartbeat_timeout_seconds"):
        parse_tool_definition(payload)


def test_legacy_tool_snapshot_keeps_its_original_timeout_payload() -> None:
    payload = build_deployment_update_tool_definition_payload()
    payload["policies"]["timeouts"].pop("heartbeat_timeout_seconds", None)
    assert (
        parse_tool_definition(payload).to_payload()["policies"]["timeouts"]
        == payload["policies"]["timeouts"]
    )


def test_deployment_update_policy_reattaches_across_worker_replacement() -> None:
    """The observing activity must outlive the controller operation it watches.

    The update recreates changed services, including the deployment worker
    running this activity, so a single attempt could neither wait out a long
    update nor reattach after its own worker was replaced. Temporal would fail
    the workflow while the controller's update succeeded.
    """

    from moonmind.workflows.skills.deployment_execution import (
        CONTROLLER_OBSERVE_TIMEOUT_SECONDS,
    )
    from moonmind.workflows.skills.deployment_tools import (
        RELEASE_JOB_BUDGET_SECONDS,
    )

    definition = parse_tool_definition(
        build_deployment_update_tool_definition_payload()
    )
    timeouts = definition.policies.timeouts
    retries = definition.policies.retries

    # Worker replacement is the normal path, so reattachment - and therefore
    # more than one attempt - is expected, not an edge case.
    assert retries.max_attempts > 1
    # The activity stays scheduled for the whole budget, which covers one
    # complete observation of a controller operation.
    assert timeouts.schedule_to_close_seconds >= RELEASE_JOB_BUDGET_SECONDS
    assert RELEASE_JOB_BUDGET_SECONDS >= CONTROLLER_OBSERVE_TIMEOUT_SECONDS
    # Attempts cover the budget end to end.
    assert (
        retries.max_attempts * timeouts.start_to_close_seconds
        >= RELEASE_JOB_BUDGET_SECONDS
    )
    # An observation window that never ends cannot notice a replaced worker.
    assert timeouts.start_to_close_seconds < RELEASE_JOB_BUDGET_SECONDS
    # A terminal failure stays terminal.
    assert retries.non_retryable_error_codes == (
        "INVALID_INPUT",
        "PERMISSION_DENIED",
        "POLICY_VIOLATION",
        "DEPLOYMENT_LOCKED",
    )


