"""Temporal workflow runtime helpers.

Public names resolve on first use (PEP 562). Importing a submodule such as
``worker_runtime`` or ``activity_catalog`` therefore loads only what that
submodule needs, instead of every Temporal service, so each worker process
pays only for the code its fleets use.
"""

from __future__ import annotations

from importlib import import_module

_EXPORT_MODULES: dict[str, tuple[str, ...]] = {
    "moonmind.workflows.temporal.activity_catalog": (
        "AGENT_RUNTIME_CONTROL_TASK_QUEUE",
        "AGENT_RUNTIME_FLEET",
        "AGENT_RUNTIME_TASK_QUEUE",
        "ARTIFACTS_FLEET",
        "ARTIFACTS_TASK_QUEUE",
        "DEPLOYMENT_FLEET",
        "DEPLOYMENT_TASK_QUEUE",
        "INTEGRATIONS_FLEET",
        "INTEGRATIONS_TASK_QUEUE",
        "LLM_FLEET",
        "LLM_TASK_QUEUE",
        "SANDBOX_FLEET",
        "SANDBOX_TASK_QUEUE",
        "TemporalActivityCatalog",
        "TemporalActivityCatalogError",
        "TemporalActivityDefinition",
        "TemporalActivityRetries",
        "TemporalActivityRoute",
        "TemporalActivityTimeouts",
        "TemporalWorkerFleet",
        "WORKFLOW_FLEET",
        "WORKFLOW_TASK_QUEUE",
        "build_default_activity_catalog",
        "get_workflow_poll_task_queues",
        "skill_policy_as_route",
    ),
    "moonmind.workflows.temporal.activity_runtime": (
        "ArtifactCreateActivityResult",
        "PlanGenerateActivityResult",
        "TemporalActivityBinding",
        "TemporalActivityRuntimeError",
        "TemporalIntegrationActivities",
        "TemporalPlanActivities",
        "TemporalSandboxActivities",
        "TemporalSkillActivities",
        "build_activity_bindings",
        "build_activity_execution_context",
        "build_activity_invocation_envelope",
        "build_compact_activity_result",
        "build_observability_summary",
    ),
    "moonmind.workflows.temporal.artifacts": (
        "ArtifactReadPolicy",
        "ArtifactRef",
        "ArtifactUploadDescriptor",
        "ExecutionRef",
        "LifecycleSweepSummary",
        "LocalTemporalArtifactStore",
        "S3TemporalArtifactStore",
        "TemporalArtifactActivities",
        "TemporalArtifactAuthorizationError",
        "TemporalArtifactError",
        "TemporalArtifactExpiredError",
        "TemporalArtifactNotFoundError",
        "TemporalArtifactRepository",
        "TemporalArtifactService",
        "TemporalArtifactStateError",
        "TemporalArtifactValidationError",
        "build_artifact_ref",
        "generate_artifact_id",
    ),
    "moonmind.workflows.temporal.remediation_context": (
        "MAX_REMEDIATION_CONTEXT_AGENT_RUN_IDS",
        "MAX_REMEDIATION_CONTEXT_TAIL_LINES",
        "REMEDIATION_CONTEXT_ARTIFACT_NAME",
        "REMEDIATION_CONTEXT_LINK_TYPE",
        "REMEDIATION_CONTEXT_SCHEMA_VERSION",
        "RemediationContextBuildResult",
        "RemediationContextBuilder",
        "RemediationContextError",
    ),
    "moonmind.workflows.temporal.remediation_actions": (
        "RemediationActionAuthorityResult",
        "RemediationActionAuthorityService",
        "RemediationActionDecision",
        "RemediationActionRisk",
        "RemediationPermissionSet",
        "RemediationSecurityProfile",
    ),
    "moonmind.workflows.temporal.remediation_tools": (
        "RemediationActionRequestPreparation",
        "RemediationEvidenceToolError",
        "RemediationEvidenceToolService",
        "RemediationLiveFollowEvent",
        "RemediationLiveFollowResult",
        "RemediationLiveFollower",
        "RemediationLogReadResult",
        "RemediationLogReader",
        "RemediationLogStream",
        "RemediationTargetHealthSnapshot",
    ),
    "moonmind.workflows.temporal.service": (
        "TemporalExecutionCancelUndeliverableError",
        "TemporalExecutionError",
        "TemporalExecutionHistoricalTypeError",
        "TemporalExecutionListResult",
        "TemporalExecutionNotFoundError",
        "TemporalExecutionRerunPlanError",
        "TemporalExecutionRerunSkillSnapshotError",
        "TemporalExecutionRetryUnavailableError",
        "TemporalExecutionService",
        "TemporalExecutionStartUnconfirmedError",
        "TemporalExecutionTargetRunChangedError",
        "TemporalExecutionValidationError",
    ),
    "moonmind.workflows.temporal.workers": (
        "ALLOWED_TEMPORAL_WORKER_FLEETS",
        "TemporalWorkerBootstrapError",
        "TemporalWorkerTopology",
        "build_all_worker_topologies",
        "build_worker_activity_bindings",
        "build_worker_topology",
        "describe_configured_worker",
        "normalize_worker_fleet",
        "require_fleet_capability_allowed",
    ),
}
_LAZY_EXPORTS = {
    name: module for module, names in _EXPORT_MODULES.items() for name in names
}


def __getattr__(name: str):
    module_name = _LAZY_EXPORTS.get(name)
    if module_name is not None:
        value = getattr(import_module(module_name), name)
    elif f"{__name__}.{name}" in _EXPORT_MODULES:
        # These submodules used to load with the package; keep attribute
        # access to them working without an explicit submodule import.
        value = import_module(f"{__name__}.{name}")
    else:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(_LAZY_EXPORTS))


__all__ = sorted(_LAZY_EXPORTS)
