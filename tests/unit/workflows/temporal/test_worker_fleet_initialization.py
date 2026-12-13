"""Each Temporal worker loads and builds only what its fleets use.

MoonLadderStudios/MoonMind#5667: every worker used to import the whole
``moonmind.workflows.temporal`` package and every fleet's tool handlers, and
each activity fleet built a planner, sandbox activities and other fleets' tool
handlers before choosing its bindings. These tests keep that work out of the
fleets that never use it while keeping every registration unchanged.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from temporalio import activity, workflow

from moonmind.workflows.skills.tool_definitions import default_registry_tool_payload
from moonmind.workflows.skills.tool_dispatcher import ToolActivityDispatcher
from moonmind.workflows.skills.tool_plan_contracts import parse_tool_definition
from moonmind.workflows.temporal import worker_runtime
from moonmind.workflows.temporal.activity_catalog import build_default_activity_catalog
from moonmind.workflows.temporal.workers import (
    AGENT_RUNTIME_FLEET,
    ALLOWED_TEMPORAL_WORKER_FLEETS,
    WORKFLOW_FLEET,
    build_worker_topology,
)
from moonmind.workflows.temporal.workflow_registry import (
    workflow_fleet_activity_handlers,
    workflow_fleet_workflow_types,
)

REPO_ROOT = Path(__file__).resolve().parents[4]
ACTIVITY_FLEETS = tuple(
    fleet for fleet in ALLOWED_TEMPORAL_WORKER_FLEETS if fleet != WORKFLOW_FLEET
)
CORE_FLEETS = ("workflow", "artifacts", "llm", "integrations")
# Activities every activity fleet registers in addition to its catalog types.
SHARED_ACTIVITY_TYPES = {
    "mm.tool.execute",
    "mm.skill.execute",
    "integration.resolve_adapter_metadata",
    "integration.get_activity_route",
    "integration.resolve_external_adapter",
    "integration.external_adapter_execution_style",
}

SECURITY_TOOLS = (
    "moonmind.workflows.skills.security_assessment",
    "moonmind.workflows.skills.security_plan_tool",
)
DEPLOYMENT_TOOLS = (
    "moonmind.workflows.skills.deployment_execution",
    "moonmind.workflows.skills.deployment_overview",
    "moonmind.workflows.skills.ops_diagnostics_execution",
)
GITLAB_TOOLS = ("moonmind.workflows.skills.gitlab_merge_request",)
AGENT_RUNTIME_ONLY = (
    "moonmind.workflows.temporal.container_job_backend",
    "moonmind.workflows.temporal.runtime.managed_session_controller",
    "moonmind.workflows.temporal.runtime.launcher",
)
TEMPORAL_SERVICES = (
    "moonmind.workflows.temporal.service",
    "moonmind.workflows.temporal.remediation_context",
    "moonmind.workflows.temporal.remediation_tools",
)
# Modules a fleet must not load at startup because it never routes them.
NOT_LOADED_BY_FLEET = {
    "artifacts": SECURITY_TOOLS + DEPLOYMENT_TOOLS + GITLAB_TOOLS + AGENT_RUNTIME_ONLY,
    "llm": SECURITY_TOOLS + DEPLOYMENT_TOOLS + GITLAB_TOOLS + AGENT_RUNTIME_ONLY,
    "integrations": SECURITY_TOOLS + DEPLOYMENT_TOOLS + AGENT_RUNTIME_ONLY,
    "sandbox": DEPLOYMENT_TOOLS + GITLAB_TOOLS + AGENT_RUNTIME_ONLY + TEMPORAL_SERVICES,
    "deployment": SECURITY_TOOLS
    + GITLAB_TOOLS
    + AGENT_RUNTIME_ONLY
    + TEMPORAL_SERVICES,
}


def _run_fresh(script: str) -> dict:
    """Run ``script`` in a fresh interpreter and return the JSON it prints."""

    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("TEMPORAL_WORKER_FLEET")
    }
    env["PYTHONPATH"] = os.pathsep.join(
        part for part in (str(REPO_ROOT), env.get("PYTHONPATH", "")) if part
    )
    completed = subprocess.run(
        [sys.executable, "-c", script],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr[-4000:]
    return json.loads(completed.stdout.strip().splitlines()[-1])


def test_package_import_defers_temporal_services_until_used():
    loaded = _run_fresh(
        """
import json, sys
import moonmind.workflows
import moonmind.workflows.temporal as temporal
before = sorted(name for name in sys.modules if name.startswith("moonmind.workflows.temporal."))
service = temporal.TemporalExecutionService
from moonmind.workflows import TemporalArtifactService
print(json.dumps({
    "before": before,
    "service": f"{service.__module__}.{service.__qualname__}",
    "artifacts": TemporalArtifactService.__module__,
    "submodule": temporal.workers.__name__,
}))
"""
    )

    assert loaded["before"] == []
    assert loaded["service"] == (
        "moonmind.workflows.temporal.service.TemporalExecutionService"
    )
    assert loaded["artifacts"] == "moonmind.workflows.temporal.artifacts"
    assert loaded["submodule"] == "moonmind.workflows.temporal.workers"


def test_worker_runtime_import_loads_no_fleet_specific_handlers():
    loaded = _run_fresh(
        """
import json, sys
import moonmind.workflows.temporal.worker_runtime
print(json.dumps(sorted(sys.modules)))
"""
    )

    fleet_specific = (
        SECURITY_TOOLS
        + DEPLOYMENT_TOOLS
        + GITLAB_TOOLS
        + AGENT_RUNTIME_ONLY
        + TEMPORAL_SERVICES
    )
    assert sorted(set(fleet_specific) & set(loaded)) == []


@pytest.mark.parametrize("fleet", sorted(NOT_LOADED_BY_FLEET))
def test_fleet_startup_skips_handlers_it_never_routes(fleet):
    result = _run_fresh(
        f"""
import asyncio, json, sys
from types import SimpleNamespace
from moonmind.workflows.temporal import worker_runtime as runtime

built = []
for name in (
    "TemporalArtifactActivities",
    "TemporalPlanActivities",
    "TemporalSandboxActivities",
    "TemporalIntegrationActivities",
    "TemporalReviewActivities",
    "AgentSkillsActivities",
):
    original = getattr(runtime, name)
    def record(*args, _name=name, _original=original, **kwargs):
        built.append(_name)
        return _original(*args, **kwargs)
    setattr(runtime, name, record)
planner = runtime._build_runtime_planner
def record_planner():
    built.append("planner")
    return planner()
runtime._build_runtime_planner = record_planner

async def main():
    resources, handlers = await runtime._build_runtime_activities(
        SimpleNamespace(fleet={fleet!r}, activity_types=())
    )
    await resources.aclose()
    return len(handlers)

handlers = asyncio.run(main())
print(json.dumps({{"modules": sorted(sys.modules), "built": sorted(built), "handlers": handlers}}))
"""
    )

    assert result["handlers"] > 0
    assert sorted(set(NOT_LOADED_BY_FLEET[fleet]) & set(result["modules"])) == []
    expected_built = {
        "artifacts": ["TemporalArtifactActivities"],
        "llm": ["TemporalPlanActivities", "TemporalReviewActivities", "planner"],
        "integrations": ["TemporalIntegrationActivities"],
        "sandbox": ["TemporalSandboxActivities"],
        "deployment": [],
    }[fleet]
    assert result["built"] == expected_built


def _tool_route_fleet(name: str) -> str:
    definition = parse_tool_definition(default_registry_tool_payload(name=name))
    return build_default_activity_catalog().resolve_skill(definition).fleet


def test_native_tool_handlers_follow_each_tools_canonical_route():
    registered: dict[str, set[str]] = {}
    for fleet in ACTIVITY_FLEETS:
        dispatcher = ToolActivityDispatcher()
        worker_runtime._register_fleet_tool_handlers(dispatcher, fleet, object())
        registered[fleet] = set(dispatcher._skill_handlers)

    routes = {
        name: _tool_route_fleet(name) for names in registered.values() for name in names
    }
    assert routes, "expected native tool handlers"
    for name, route in sorted(routes.items()):
        assert (
            name in registered[route]
        ), f"{name} routes to {route} but that fleet has no handler for it"
    for fleet, names in registered.items():
        if names:
            assert any(
                routes[name] == fleet for name in names
            ), f"{fleet} registers tools that never route to it: {sorted(names)}"


def _activity_names(handlers) -> list[str]:
    return sorted(activity._Definition.must_from_callable(h).name for h in handlers)


def _catalog_activity_types(fleet: str) -> set[str]:
    return {
        definition.activity_type
        for definition in build_default_activity_catalog().activities
        if definition.fleet == fleet
    }


@asynccontextmanager
async def _no_database():
    raise AssertionError("worker startup must not open a database session")
    yield  # pragma: no cover


def _agent_runtime_patches():
    run_supervisor = MagicMock()
    run_supervisor.reconcile = AsyncMock(return_value=[])
    session_controller = MagicMock()
    session_controller.reconcile = AsyncMock(return_value=[])
    session_controller.reap_orphan_session_containers = AsyncMock(
        return_value=SimpleNamespace(reaped_containers=0, reaped_volumes=0)
    )
    deps = (MagicMock(), run_supervisor, MagicMock(), session_controller, MagicMock())
    backend_settings = SimpleNamespace(
        enabled=False,
        raw_cli_enabled=False,
        kind="docker",
        default_backend_ref="local-docker",
    )
    return (
        patch.object(worker_runtime, "_build_agent_runtime_deps", return_value=deps),
        patch.object(
            worker_runtime,
            "resolve_container_backend_settings",
            return_value=backend_settings,
        ),
        patch(
            "moonmind.workflows.temporal.container_job_backend.DockerContainerJobBackend"
        ),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("fleet", ACTIVITY_FLEETS)
async def test_each_activity_fleet_keeps_its_complete_registrations(fleet):
    patches = _agent_runtime_patches() if fleet == AGENT_RUNTIME_FLEET else ()
    with patch.object(worker_runtime, "get_async_session_context", _no_database):
        for item in patches:
            item.start()
        try:
            resources, handlers = await worker_runtime._build_runtime_activities(
                SimpleNamespace(fleet=fleet, activity_types=())
            )
            await resources.aclose()
        finally:
            for item in patches:
                item.stop()

    assert _activity_names(handlers) == sorted(
        _catalog_activity_types(fleet) | SHARED_ACTIVITY_TYPES
    )


@pytest.mark.asyncio
async def test_core_process_registers_every_fleet_on_its_own_queues(monkeypatch):
    topologies = tuple(build_worker_topology(fleet=fleet) for fleet in CORE_FLEETS)
    monkeypatch.setattr(
        worker_runtime, "describe_configured_workers", lambda **_kw: topologies
    )
    monkeypatch.setattr(
        worker_runtime, "enforce_obsolete_configuration_at_startup", lambda *_a: None
    )
    monkeypatch.setattr(
        worker_runtime, "start_healthcheck_server", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        worker_runtime.Client, "connect", AsyncMock(return_value=object())
    )
    monkeypatch.setattr(worker_runtime, "get_async_session_context", _no_database)
    registered: dict[str, dict] = {}

    def worker(_client, **kwargs):
        registered[kwargs["task_queue"]] = {
            "activities": _activity_names(kwargs["activities"]),
            "workflows": sorted(
                workflow._Definition.must_from_class(cls).name
                for cls in kwargs["workflows"]
            ),
            "limits": {
                key: value
                for key, value in kwargs.items()
                if key.startswith("max_concurrent")
            },
        }
        return SimpleNamespace(is_running=True, run=AsyncMock(), shutdown=AsyncMock())

    monkeypatch.setattr(worker_runtime, "Worker", worker)

    async def serve(workers, *, ready, stopping):
        await ready()

    monkeypatch.setattr(
        "moonmind.workflows.temporal.worker_lifecycle.serve_workers", serve
    )

    await worker_runtime.main_async()

    expected = {}
    for topology in topologies:
        if topology.fleet == WORKFLOW_FLEET:
            activities = _activity_names(workflow_fleet_activity_handlers())
            workflows = sorted(workflow_fleet_workflow_types(None))
        else:
            activities = sorted(
                _catalog_activity_types(topology.fleet) | SHARED_ACTIVITY_TYPES
            )
            workflows = []
        for queue in topology.task_queues:
            expected[queue] = {
                "activities": activities,
                "workflows": workflows,
                "limits": worker_runtime._worker_concurrency_kwargs(topology, queue),
            }
    assert registered == expected
