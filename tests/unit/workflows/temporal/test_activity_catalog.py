"""Unit tests for the Temporal activity catalog and routing topology."""

from __future__ import annotations

import pytest
from temporalio import activity

from moonmind.config.settings import TemporalSettings
from moonmind.workflows.skills.tool_plan_contracts import parse_tool_definition
from moonmind.workflows.temporal.activity_catalog import (
    ARTIFACTS_FLEET,
    ARTIFACTS_TASK_QUEUE,
    DEPLOYMENT_FLEET,
    DEPLOYMENT_TASK_QUEUE,
    INTEGRATIONS_FLEET,
    INTEGRATIONS_TASK_QUEUE,
    LLM_FLEET,
    LLM_TASK_QUEUE,
    SANDBOX_FLEET,
    SANDBOX_TASK_QUEUE,
    AGENT_RUNTIME_FLEET,
    AGENT_RUNTIME_TASK_QUEUE,
    TemporalActivityCatalogError,
    build_default_activity_catalog,
)
from moonmind.workflows.temporal.activity_runtime import (
    _ACTIVITY_HANDLER_ATTRS,
    validate_activity_catalog_runtime_bindings,
)
from moonmind.workflows.temporal.workflow_registry import (
    workflow_fleet_activity_handlers,
)


def _skill_definition(
    *,
    activity_type: str = "mm.skill.execute",
    capabilities: list[str] | None = None,
    start_to_close_seconds: int = 120,
    schedule_to_close_seconds: int = 300,
    binding_reason: str | None = None,
) -> object:
    return parse_tool_definition(
        {
            "name": "test.skill",
            "description": "Test skill",
            "inputs": {"schema": {"type": "object", "properties": {}}},
            "outputs": {"schema": {"type": "object", "properties": {}}},
            "executor": {
                "activity_type": activity_type,
                "selector": {"mode": "by_capability"},
                **(
                    {"binding_reason": binding_reason}
                    if binding_reason is not None
                    else {}
                ),
            },
            "requirements": {"capabilities": capabilities or ["llm"]},
            "policies": {
                "timeouts": {
                    "start_to_close_seconds": start_to_close_seconds,
                    "schedule_to_close_seconds": schedule_to_close_seconds,
                },
                "retries": {"max_attempts": 2, "non_retryable_error_codes": []},
            },
        }
    )

def test_default_catalog_exposes_canonical_queues_and_fleets():
    catalog = build_default_activity_catalog()

    assert catalog.resolve_activity("artifact.read").task_queue == ARTIFACTS_TASK_QUEUE
    assert catalog.resolve_activity("plan.generate").task_queue == LLM_TASK_QUEUE
    assert (
        catalog.resolve_activity("workspace.capture_checkpoint").task_queue
        == SANDBOX_TASK_QUEUE
    )
    assert (
        catalog.resolve_activity("integration.openclaw.execute").task_queue
        == INTEGRATIONS_TASK_QUEUE
    )
    omnigent_route = catalog.resolve_activity("integration.omnigent.execute")
    assert omnigent_route.task_queue == AGENT_RUNTIME_TASK_QUEUE
    assert omnigent_route.capability_class == "agent_runtime"
    assert omnigent_route.heartbeat_required is True
    assert (
        catalog.resolve_activity("integration.omnigent.execute").task_queue
        == AGENT_RUNTIME_TASK_QUEUE
    )
    assert (
        catalog.resolve_activity("container_job.submit").task_queue
        == AGENT_RUNTIME_TASK_QUEUE
    )
    assert (
        catalog.resolve_activity("execution.record_terminal_state").task_queue
        == ARTIFACTS_TASK_QUEUE
    )
    assert (
        catalog.resolve_activity("execution.record_terminal_state").fleet
        == ARTIFACTS_FLEET
    )
    assert (
        catalog.resolve_activity("execution.notify_completion").task_queue
        == AGENT_RUNTIME_TASK_QUEUE
    )
    assert (
        catalog.resolve_activity("execution.notify_completion").fleet
        == AGENT_RUNTIME_FLEET
    )
    assert catalog.resolve_activity("container_job.submit").fleet == AGENT_RUNTIME_FLEET
    assert (
        catalog.resolve_activity("container_job.submit").capability_class
        == "docker_workload"
    )
    assert (
        catalog.resolve_activity("oauth_session.start_auth_runner").task_queue
        == AGENT_RUNTIME_TASK_QUEUE
    )
    assert catalog.resolve_activity("oauth_session.start_auth_runner").fleet == AGENT_RUNTIME_FLEET

    fleets = {fleet.fleet: fleet for fleet in catalog.fleets}
    assert fleets[ARTIFACTS_FLEET].task_queues == (ARTIFACTS_TASK_QUEUE,)
    assert fleets[LLM_FLEET].task_queues == (LLM_TASK_QUEUE,)
    assert fleets[SANDBOX_FLEET].task_queues == (
        SANDBOX_TASK_QUEUE, SANDBOX_TASK_QUEUE + ".publication-v1",
    )
    assert fleets[INTEGRATIONS_FLEET].task_queues == (INTEGRATIONS_TASK_QUEUE,)
    assert fleets[DEPLOYMENT_FLEET].task_queues == (DEPLOYMENT_TASK_QUEUE,)
    assert "deployment_control" in fleets[DEPLOYMENT_FLEET].capabilities
    assert "docker_workload" in fleets[AGENT_RUNTIME_FLEET].capabilities


@pytest.mark.parametrize(
    "activity_type",
    [
        "artifact.pin",
        "artifact.unpin",
        "artifact.compute_preview",
        "artifact.list_for_execution",
        # memory.apply_policy reported applied changes it never wrote.
        "memory.evaluate_proposals",
        "memory.apply_policy",
        "sandbox.checkout_repo",
        "sandbox.apply_patch",
        "sandbox.run_command",
        "sandbox.run_tests",
        "workload.run",
        "github_issue.assess_legacy",
        "github_issue.plan_legacy_repair",
        "codex.direct_drain_report",
    ],
)
def test_activities_without_a_producer_are_not_registered(activity_type) -> None:
    catalog = build_default_activity_catalog()

    with pytest.raises(TemporalActivityCatalogError, match="Unknown"):
        catalog.resolve_activity(activity_type)
    assert activity_type not in _ACTIVITY_HANDLER_ATTRS


def test_agent_runtime_control_queue_must_be_isolated() -> None:
    temporal_settings = TemporalSettings(
        activity_agent_runtime_task_queue="shared-agent-runtime",
        activity_agent_runtime_control_task_queue="shared-agent-runtime",
    )

    with pytest.raises(TemporalActivityCatalogError, match="must be isolated"):
        build_default_activity_catalog(temporal_settings)


def test_default_catalog_matches_runtime_binding_inventory() -> None:
    """Every concrete handler must be routable, and every route executable."""
    catalog = build_default_activity_catalog()
    catalog_activity_types = {
        definition.activity_type for definition in catalog.activities
    }
    workflow_local_activity_types = {
        activity._Definition.must_from_callable(handler).name
        for handler in workflow_fleet_activity_handlers()
    }
    catalog_workflow_local_activity_types = (
        catalog_activity_types & workflow_local_activity_types
    )

    validate_activity_catalog_runtime_bindings(catalog)
    assert catalog_workflow_local_activity_types == {
        "integration.resolve_adapter_metadata",
        "checkpoint_branch.turn.mark_running",
        "checkpoint_branch.turn.persist_terminal",
        "checkpoint_branch.turn.persist_terminal_rejection",
    }
    assert catalog_activity_types - catalog_workflow_local_activity_types == (
        set(_ACTIVITY_HANDLER_ATTRS) - {"mm.tool.execute"}
    )


def test_terminal_evidence_evaluation_routes_to_agent_runtime_fleet() -> None:
    temporal_settings = TemporalSettings()
    catalog = build_default_activity_catalog(temporal_settings)
    route = catalog.resolve_activity(
        "agent_runtime.evaluate_terminal_evidence"
    )

    assert route.fleet == AGENT_RUNTIME_FLEET
    assert (
        route.task_queue
        == temporal_settings.activity_agent_runtime_control_task_queue
    )
    fleet = {item.fleet: item for item in catalog.fleets}[AGENT_RUNTIME_FLEET]
    assert fleet.task_queues == (
        AGENT_RUNTIME_TASK_QUEUE,
        temporal_settings.activity_agent_runtime_control_task_queue,
        AGENT_RUNTIME_TASK_QUEUE + ".publication-v1",
        temporal_settings.activity_agent_runtime_control_task_queue + ".publication-v1",
    )


def test_plan_generate_timeout_budget_allows_retry_after_attempt_timeout():
    catalog = build_default_activity_catalog()

    route = catalog.resolve_activity("plan.generate")

    assert route.timeouts.start_to_close_seconds == 300
    assert route.timeouts.schedule_to_close_seconds == 900
    assert (
        route.timeouts.schedule_to_close_seconds
        > route.timeouts.start_to_close_seconds
    )
    assert route.retries.max_attempts == 3

def test_launch_session_timeout_budget_covers_cold_sidecar_startup():
    catalog = build_default_activity_catalog()

    route = catalog.resolve_activity("agent_runtime.launch_session")

    assert route.timeouts.start_to_close_seconds == 300
    assert route.timeouts.schedule_to_close_seconds == 1200
    assert route.timeouts.heartbeat_timeout_seconds == 120
    assert route.heartbeat_required is True
    assert route.retries.max_attempts == 3

def test_managed_status_timeout_budget_covers_worker_fleet_rollout():
    catalog = build_default_activity_catalog()

    route = catalog.resolve_activity("agent_runtime.status")

    assert route.timeouts.start_to_close_seconds == 60
    assert route.timeouts.schedule_to_close_seconds == 600
    assert route.timeouts.heartbeat_timeout_seconds == 30
    assert route.heartbeat_required is True
    assert route.retries.max_attempts == 2

def test_resolve_skill_uses_capability_routing_for_mm_skill_execute():
    catalog = build_default_activity_catalog()

    llm_route = catalog.resolve_skill(_skill_definition(capabilities=["llm"]))
    sandbox_route = catalog.resolve_skill(_skill_definition(capabilities=["sandbox"]))
    docker_workload_route = catalog.resolve_skill(
        _skill_definition(capabilities=["docker_workload"])
    )
    integration_route = catalog.resolve_skill(
        _skill_definition(capabilities=["integration:jira"])
    )
    omnigent_route = catalog.resolve_skill(
        _skill_definition(capabilities=["integration:omnigent"])
    )
    artifact_route = catalog.resolve_skill(
        _skill_definition(capabilities=["artifacts"])
    )
    deployment_route = catalog.resolve_skill(
        _skill_definition(capabilities=["deployment_control", "docker_admin"])
    )

    assert llm_route.fleet == LLM_FLEET
    assert llm_route.task_queue == LLM_TASK_QUEUE
    assert sandbox_route.fleet == SANDBOX_FLEET
    assert sandbox_route.task_queue == SANDBOX_TASK_QUEUE
    assert docker_workload_route.fleet == AGENT_RUNTIME_FLEET
    assert docker_workload_route.task_queue == AGENT_RUNTIME_TASK_QUEUE
    assert docker_workload_route.capability_class == "docker_workload"
    assert integration_route.fleet == INTEGRATIONS_FLEET
    assert integration_route.task_queue == INTEGRATIONS_TASK_QUEUE
    assert omnigent_route.fleet == INTEGRATIONS_FLEET
    assert omnigent_route.task_queue == INTEGRATIONS_TASK_QUEUE
    assert artifact_route.fleet == ARTIFACTS_FLEET
    assert artifact_route.task_queue == ARTIFACTS_TASK_QUEUE
    assert deployment_route.fleet == DEPLOYMENT_FLEET
    assert deployment_route.task_queue == DEPLOYMENT_TASK_QUEUE
    assert deployment_route.capability_class == "deployment_control"

def test_resolve_skill_preserves_skill_policy_timeouts():
    catalog = build_default_activity_catalog()
    route = catalog.resolve_skill(
        _skill_definition(
            capabilities=["sandbox"],
            start_to_close_seconds=42,
            schedule_to_close_seconds=420,
        )
    )

    assert route.task_queue == SANDBOX_TASK_QUEUE
    assert route.timeouts.start_to_close_seconds == 42
    assert route.timeouts.schedule_to_close_seconds == 420

def test_resolve_skill_rejects_incompatible_routing_capabilities():
    catalog = build_default_activity_catalog()

    with pytest.raises(TemporalActivityCatalogError, match="incompatible"):
        catalog.resolve_skill(_skill_definition(capabilities=["llm", "sandbox"]))

def test_resolve_explicit_activity_uses_catalog_binding():
    catalog = build_default_activity_catalog()
    route = catalog.resolve_skill(
        _skill_definition(
            activity_type="integration.openclaw.execute",
            capabilities=["integration:openclaw"],
            binding_reason="specialized_credentials",
        )
    )

    assert route.activity_type == "integration.openclaw.execute"
    assert route.fleet == INTEGRATIONS_FLEET
    assert route.task_queue == INTEGRATIONS_TASK_QUEUE


def test_resolve_explicit_activity_requires_binding_reason():
    catalog = build_default_activity_catalog()

    with pytest.raises(ValueError, match="binding_reason"):
        catalog.resolve_skill(
            _skill_definition(
                activity_type="integration.openclaw.execute",
                capabilities=["integration:openclaw"],
            )
        )

def test_manifest_ingest_activity_routes_are_retired():
    # MoonLadderStudios/MoonMind#4192: the native ManifestIngest product is
    # removed. The catalog must not register manifest activity types.
    catalog = build_default_activity_catalog()

    assert "manifest.compile" not in {
        definition.activity_type for definition in catalog.activities
    }
    assert "manifest.write_summary" not in {
        definition.activity_type for definition in catalog.activities
    }


def test_removed_external_provider_activity_routes_are_retired():
    """Codex Cloud and Jules were removed; their activity families stay gone."""
    catalog = build_default_activity_catalog()
    activity_types = {definition.activity_type for definition in catalog.activities}

    assert not {
        activity_type
        for activity_type in activity_types
        if activity_type.startswith(("integration.jules.", "integration.codex_cloud."))
    }
    for fleet in catalog.fleets:
        assert "integration:jules" not in fleet.capabilities


def test_checkpoint_activity_routes_stay_on_allowed_fleets():
    catalog = build_default_activity_catalog()

    expected = {
        "agent_runtime.capture_workspace_checkpoint": (
            AGENT_RUNTIME_FLEET,
            AGENT_RUNTIME_TASK_QUEUE,
        ),
        "workspace.capture_checkpoint": (SANDBOX_FLEET, SANDBOX_TASK_QUEUE),
        "workspace.apply_policy": (SANDBOX_FLEET, SANDBOX_TASK_QUEUE),
        "workspace.classify_git_effect": (SANDBOX_FLEET, SANDBOX_TASK_QUEUE),
        "step_checkpoint.create": (ARTIFACTS_FLEET, ARTIFACTS_TASK_QUEUE),
        "step_checkpoint.create_v2": (ARTIFACTS_FLEET, ARTIFACTS_TASK_QUEUE),
        "step_checkpoint.validate": (ARTIFACTS_FLEET, ARTIFACTS_TASK_QUEUE),
    }

    for activity_type, (fleet, task_queue) in expected.items():
        route = catalog.resolve_activity(activity_type)
        assert route.fleet == fleet
        assert route.task_queue == task_queue
        assert route.timeouts.start_to_close_seconds > 0
        assert route.retries.max_attempts >= 1

    fleets = {fleet.fleet: fleet for fleet in catalog.fleets}
    assert (
        "agent_runtime.capture_workspace_checkpoint"
        in fleets[AGENT_RUNTIME_FLEET].activity_types
    )
    assert "workspace.capture_checkpoint" in fleets[SANDBOX_FLEET].activity_types
    assert "step_checkpoint.create" in fleets[ARTIFACTS_FLEET].activity_types
    assert "step_checkpoint.create_v2" in fleets[ARTIFACTS_FLEET].activity_types


@pytest.mark.parametrize(
    "activity_type",
    [
        "artifact.create",
        "artifact.write_complete",
        "workspace.capture_checkpoint",
        "step_checkpoint.create",
        "step_checkpoint.create_v2",
    ],
)
def test_artifact_writes_wait_out_a_full_store_until_the_next_cleanup(activity_type):
    """A full artifact store frees space only at the next hourly cleanup.

    The parent workflow used to fail within a minute of storage filling up,
    and a checkpoint write after completed steps failed a run when a host disk
    stall froze the artifacts worker for two and a half minutes. The retry
    schedule it actually builds must keep the write alive past one whole
    cleanup cycle while staying bounded.
    """

    from moonmind.workflows.temporal.workflows.run import MoonMindRunWorkflow

    route = build_default_activity_catalog().resolve_activity(activity_type)
    policy = MoonMindRunWorkflow()._retry_policy_for_route(route)
    interval = policy.initial_interval.total_seconds()
    cap = policy.maximum_interval.total_seconds()
    waits = []
    for _ in range(policy.maximum_attempts - 1):
        waits.append(min(interval, cap))
        interval *= policy.backoff_coefficient

    cleanup_cycle_seconds = 60 * 60
    assert sum(waits) >= cleanup_cycle_seconds
    assert route.timeouts.schedule_to_close_seconds >= cleanup_cycle_seconds
    assert route.timeouts.schedule_to_close_seconds <= 2 * cleanup_cycle_seconds
    assert policy.maximum_attempts > 0


def test_checkpoint_persistence_binds_real_handlers_only_on_capable_fleet():
    from moonmind.workflows.temporal.activity_catalog import TemporalActivityCatalog
    from moonmind.workflows.temporal.activity_runtime import build_activity_bindings
    from moonmind.workflows.temporal.workflow_registry import checkpoint_branch_activity_handlers
    catalog = build_default_activity_catalog()
    handlers = checkpoint_branch_activity_handlers()
    names = {activity._Definition.must_from_callable(handler).name for handler in handlers}
    focused = TemporalActivityCatalog(activities=tuple(item for item in catalog.activities if item.activity_type in names), fleets=catalog.fleets)
    bindings = build_activity_bindings(focused, fleets=[ARTIFACTS_FLEET])
    assert {binding.handler for binding in bindings} == set(handlers)
    assert all(binding.task_queue == ARTIFACTS_TASK_QUEUE for binding in bindings)
    assert all(item.capability_class == "artifacts" for item in focused.activities)
    for fleet in (LLM_FLEET, SANDBOX_FLEET, INTEGRATIONS_FLEET, AGENT_RUNTIME_FLEET):
        assert build_activity_bindings(focused, fleets=[fleet]) == ()
    # Previously scheduled workflow-queue tasks retain their actual handlers.
    assert set(handlers).issubset(workflow_fleet_activity_handlers())


def test_product_projection_policy_covers_actual_registered_classes():
    from temporalio import workflow
    from moonmind.workflows.temporal.workflow_registry import (
        workflow_fleet_workflow_classes, workflow_projection_scopes,
        workflow_projection_scope, require_product_projection, WorkflowProjectionExcluded,
    )
    classes = workflow_fleet_workflow_classes()
    names = {workflow._Definition.must_from_class(cls).name for cls in classes}
    scopes = workflow_projection_scopes()
    assert set(scopes) == names
    # MoonLadderStudios/MoonMind#4192: the native ManifestIngest product is
    # retired. MoonMind.UserWorkflow is the only product-scope workflow;
    # ManifestIngest rows stay readable as old-release replay/drain evidence
    # but are never registered or launched by the new release.
    assert {name for name in names if scopes[name] == "product"} == {"MoonMind.UserWorkflow"}
    for name in names:
        if scopes[name] == "product":
            require_product_projection(name)
        else:
            with pytest.raises(WorkflowProjectionExcluded):
                require_product_projection(name)
    assert workflow_projection_scope("new-unregistered-workflow") == "unknown"
    with pytest.raises(WorkflowProjectionExcluded):
        require_product_projection("new-unregistered-workflow")


@pytest.mark.parametrize("name", [None, "", " ", "MoonMind.FutureWorkflow"])
def test_unknown_projection_types_fail_explicitly(name):
    from moonmind.workflows.temporal.workflow_registry import (
        require_product_projection, WorkflowProjectionExcluded,
    )
    with pytest.raises(WorkflowProjectionExcluded) as failure:
        require_product_projection(name)
    assert failure.value.scope == "unknown"
    assert failure.value.code == "workflow_type_unknown"
