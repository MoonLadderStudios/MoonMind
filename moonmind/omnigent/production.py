"""All-or-nothing production assembly for the generic Omnigent host plane."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any

from moonmind.auth.resolvers import (
    DbEncryptedSecretResolver,
    EnvSecretResolver,
    ExecSecretResolver,
    RootSecretResolver,
)
from moonmind.auth.secret_refs import SecretBackend
from moonmind.config.settings import settings
from moonmind.omnigent.bootstrap.image_resolution import running_server_container_id
from moonmind.omnigent.bridge_artifacts import TemporalOmnigentArtifactGateway
from moonmind.omnigent.bridge_store import OmnigentBridgeSessionStore
from moonmind.omnigent.credential_materializers import (
    OmnigentCredentialProvisioningService,
    build_default_credential_materializer_registry,
)
from moonmind.omnigent.deployment_identity import (
    resolve_deployed_server_build_digest,
)
from moonmind.omnigent.control_plane.cleanup_authority import (
    CanonicalCleanupAuthority,
)
from moonmind.omnigent.control_plane.repositories import OmnigentControlPlaneStore
from moonmind.omnigent.control_plane.turn_commands import CanonicalTurnCommandService
from moonmind.omnigent.execute import run_omnigent_execution
from moonmind.omnigent.harness_platform.catalog_service import (
    DbHarnessCatalogRepository,
    OmnigentHarnessCatalogService,
)
from moonmind.omnigent.harness_platform.failures import (
    HarnessPlatformError,
    HarnessPlatformFailure,
)
from moonmind.omnigent.harness_platform.host_classes import (
    DEFAULT_HOST_CLASS_TEMPLATES,
    OmnigentHostClassSelector,
)
from moonmind.omnigent.harness_platform.planning_service import (
    ArtifactPlanningSkillResolver,
    OmnigentExecutionPlanningService,
    OmnigentPlannedHostResolver,
)
from moonmind.omnigent.harness_platform.stores import (
    DbExecutionPlanStore,
    DbExecutionPlanUsageStore,
)
from moonmind.omnigent.host_leases import DbOmnigentHostLeaseRepository
from moonmind.omnigent.host_runtime import GenericOmnigentHostRuntime
from moonmind.omnigent.host_services import (
    DockerCommandBackend,
    DockerOmnigentHostAttestor,
    DockerOmnigentHostCleanupService,
    DockerOmnigentHostLauncher,
    OmnigentEgressService,
    OmnigentGithubCredentialService,
    OmnigentHostRegistrationService,
    OmnigentMountedToolService,
    OmnigentRuntimeEnvironmentService,
    OmnigentRuntimeScriptService,
    OmnigentSkillDeliveryService,
    OmnigentWorkspaceMaterializer,
)
from moonmind.omnigent.host_services.upstream_probes import (
    read_server_harness_catalog,
)
from moonmind.omnigent.host_capacity import GenericHostCapacityAdmission
from moonmind.omnigent.provider_leases import OmnigentProviderLeaseCoordinator
from moonmind.omnigent.transport import OmnigentTransportPool
from moonmind.omnigent.realizers.generic_host import GenericOmnigentHostRealizer
from moonmind.omnigent.realizers.registry import OmnigentExecutionRealizerRegistry
from moonmind.omnigent.runtime_bindings import DbRuntimeBindingStore
from moonmind.omnigent.secret_resolution import OmnigentSecretResolutionService
from moonmind.omnigent.session_cleanup import OmnigentSessionCleanupService
from moonmind.omnigent.settings import (
    generic_host_enabled,
    opencode_support_enabled,
    resolved_api_token,
    resolved_host_runner_token,
    resolved_machine_principal,
    resolved_proxy_forward_headers,
    resolved_server_url,
)
from moonmind.omnigent.workspace_publication import (
    OmnigentWorkspacePublicationService,
)
from moonmind.provider_profiles.lease_client import ProviderProfileLeaseClient
from moonmind.workflows.adapters.omnigent_client import OmnigentHttpClient
from moonmind.workflows.temporal.client import TemporalClientAdapter

@dataclass(frozen=True)
class GenericOmnigentExecutionServices:
    planning_service: OmnigentExecutionPlanningService
    realizer_registry: OmnigentExecutionRealizerRegistry
    catalog_service: OmnigentHarnessCatalogService
    runtime_binding_store: DbRuntimeBindingStore
    host_lease_repository: DbOmnigentHostLeaseRepository
    generic_realizer: GenericOmnigentHostRealizer
    planned_host_resolver: Any | None = None


# MoonLadderStudios/MoonMind#3878: the services graph is rebuilt per execution,
# so the pooled transport has to live outside it or nothing would be pooled
# across concurrent runs. The worker process owns this pool's lifecycle and
# closes it on shutdown; nothing else may close it.
_TRANSPORT_POOL: OmnigentTransportPool | None = None


def omnigent_transport_pool() -> OmnigentTransportPool:
    """Return the process-wide pooled Omnigent HTTP/SSE transport."""

    global _TRANSPORT_POOL
    if _TRANSPORT_POOL is None:
        _TRANSPORT_POOL = OmnigentTransportPool()
    return _TRANSPORT_POOL


async def close_omnigent_transport_pool() -> None:
    """Close the process-wide pooled transport. Idempotent."""

    global _TRANSPORT_POOL
    pool, _TRANSPORT_POOL = _TRANSPORT_POOL, None
    if pool is not None:
        await pool.aclose()


def _production_host_class_selector() -> OmnigentHostClassSelector:
    templates = tuple(
        template
        for template in DEFAULT_HOST_CLASS_TEMPLATES
        if template.host_class_id != "omnigent-opencode" or opencode_support_enabled()
    )
    return OmnigentHostClassSelector(templates=templates)


def build_omnigent_secret_resolver() -> RootSecretResolver:
    # Vault is deliberately not inferred: a deployment that uses vault:// refs
    # must register its configured Vault adapter at the canonical root boundary.
    return RootSecretResolver(
        {
            SecretBackend.ENV: EnvSecretResolver(),
            SecretBackend.DB_ENCRYPTED: DbEncryptedSecretResolver(),
            SecretBackend.EXEC: ExecSecretResolver(),
        }
    )


async def _read_bundled_server_catalog() -> dict[str, Any]:
    return await read_server_harness_catalog(
        container_name=await running_server_container_id(os.environ)
    )


def build_generic_omnigent_execution_services(
    *,
    session_factory: Any,
    artifact_gateway: Any | None = None,
    run_store: Any | None = None,
    catalog_observation_overlay: Any | None = None,
) -> GenericOmnigentExecutionServices:
    """Build a complete registry or fail before the worker handles a request."""

    if not generic_host_enabled():
        raise HarnessPlatformError(
            "generic Omnigent host execution is disabled",
            code=HarnessPlatformFailure.OMNIGENT_GENERIC_REALIZER_NOT_READY,
        )
    server_url = resolved_server_url()
    host_server_url = str(os.getenv("MOONMIND_OMNIGENT_HOST_SERVER_URL") or "").strip()
    expected_owner = str(
        os.getenv("MOONMIND_OMNIGENT_EXPECTED_HOST_OWNER") or ""
    ).strip()
    if not server_url or not host_server_url or not expected_owner:
        raise HarnessPlatformError(
            "generic Omnigent host endpoint and owner configuration is incomplete",
            code=HarnessPlatformFailure.OMNIGENT_GENERIC_REALIZER_NOT_READY,
        )
    from moonmind.workflows.temporal.activities.omnigent_session_activities import (
        bind_remediation_context_inputs,
    )
    from moonmind.workflows.temporal.activities.provider_account_usage_activities import (
        capture_owned_usage,
    )
    from moonmind.workflows.temporal.scoped_artifacts import (
        ScopedTemporalArtifactService,
    )

    artifacts = artifact_gateway or TemporalOmnigentArtifactGateway(session_factory)
    bridge_store = run_store or OmnigentBridgeSessionStore(session_factory)
    transport_pool = omnigent_transport_pool()
    client = OmnigentHttpClient(
        base_url=server_url,
        api_token=resolved_api_token(),
        # Pooled, lifecycle-managed transport instead of a fresh connection per
        # call (MoonLadderStudios/MoonMind#3878).
        client=transport_pool.client(),
        upstream_header_allowlist=resolved_proxy_forward_headers(),
        machine_principal=resolved_machine_principal(),
        harness_catalog_reader=_read_bundled_server_catalog,
    )
    catalogs = DbHarnessCatalogRepository(session_factory)
    selector = _production_host_class_selector()
    planning = OmnigentExecutionPlanningService(
        session_factory=session_factory,
        catalog_repository=catalogs,
        plan_usage_store=DbExecutionPlanUsageStore(session_factory),
        skill_resolver=ArtifactPlanningSkillResolver(artifacts),
        artifact_gateway=artifacts,
        host_class_selector=selector,
    )
    docker = DockerCommandBackend()

    async def daemon_command(
        argv: list[str], input_bytes: bytes | None = None
    ) -> tuple[int, str, str]:
        return await docker.run(argv, input_bytes=input_bytes, check=False)

    workspace_root = os.getenv("WORKFLOW_WORKSPACE_ROOT", "/work/agent_jobs")
    workspace_volume = os.getenv(
        "MOONMIND_AGENT_WORKSPACES_VOLUME_NAME", "agent_workspaces"
    )
    credentials = OmnigentCredentialProvisioningService(
        session_factory=session_factory,
        secret_resolution_service=OmnigentSecretResolutionService(
            session_factory=session_factory,
            resolver=build_omnigent_secret_resolver(),
        ),
        registry=build_default_credential_materializer_registry(),
        artifact_gateway=artifacts,
    )
    # Aggregate host count and cold-launch rate (#3878 invariant 7). One
    # instance is shared: the realizer uses it for the fail-closed pre-check and
    # the lease repository enforces it atomically with the lease itself.
    host_capacity_admission = GenericHostCapacityAdmission.from_environment(
        session_factory=session_factory
    )

    repository_credentials = OmnigentGithubCredentialService(
        docker,
        session_factory=session_factory,
        artifact_gateway=artifacts,
    )
    host_runtime = GenericOmnigentHostRuntime(
        launcher=DockerOmnigentHostLauncher(
            backend=docker,
            runtime_scripts=OmnigentRuntimeScriptService(),
            server_url=host_server_url,
            host_api_token=resolved_host_runner_token(),
        ),
        workspace_service=OmnigentWorkspaceMaterializer(
            command_runner=daemon_command,
            workspace_root=workspace_root,
            workspace_volume=workspace_volume,
            artifact_service=artifacts,
            remediation_artifact_service=ScopedTemporalArtifactService(session_factory),
            repository_credential_service=repository_credentials,
        ),
        skill_service=OmnigentSkillDeliveryService(
            workspace_root=workspace_root,
            workspace_volume=workspace_volume,
            artifact_gateway=artifacts,
        ),
        tool_service=OmnigentMountedToolService(backend=docker),
        github_credential_service=repository_credentials,
        egress_service=OmnigentEgressService(backend=docker, artifacts=artifacts),
        runtime_environment_service=OmnigentRuntimeEnvironmentService(
            moonmind_url=str(os.getenv("MOONMIND_URL") or "http://api:8000"),
            signing_secret=str(settings.security.JWT_SECRET_KEY or ""),
        ),
        registration_waiter=OmnigentHostRegistrationService(
            client=client, expected_owner=expected_owner, backend=docker
        ),
        host_attestor=DockerOmnigentHostAttestor(
            backend=docker, client=client, artifacts=artifacts
        ),
        cleanup_service=DockerOmnigentHostCleanupService(docker),
    )

    async def session_driver(request, *, session_authority_sink, **continuation):
        return await run_omnigent_execution(
            request,
            artifact_gateway=artifacts,
            run_store=bridge_store,
            session_authority_sink=session_authority_sink,
            transport_pool=transport_pool,
            **continuation,
        )

    temporal_adapter = TemporalClientAdapter()

    async def notify_execution_state(
        workflow_id: str,
        state: str,
        reason: str,
    ) -> None:
        # MoonLadderStudios/MoonMind#1088: retained-for-old-histories /
        # mixed-worker compatibility. This Activity-side notifier signals
        # only the classified legacy ``child_state_changed`` name consumed
        # by the retained ``MoonMindUserWorkflow.child_state_changed``
        # handler; it is not a new-write path (new Temporal child
        # histories use the typed ``agent_run_progress`` projection via
        # the cutover gate in ``agent_run.py``).
        handle = await temporal_adapter.get_workflow_handle(workflow_id)
        await handle.signal(
            "child_state_changed",
            args=[state, reason],
        )

    async def cancel_host_container_jobs(host_lease_ref: str) -> dict[str, Any]:
        from api_service.services.container_jobs import ContainerJobService

        async with session_factory() as session:
            results = await ContainerJobService(
                session, temporal=temporal_adapter
            ).cancel_host_jobs(source_kind="omnigent", session_id=host_lease_ref)
            await session.commit()
        return {
            "status": "completed",
            "canceledJobIds": [item.job_id for item in results if item.accepted],
        }

    runtime_bindings = DbRuntimeBindingStore(session_factory)
    host_leases = DbOmnigentHostLeaseRepository(
        session_factory,
        capacity_admission=host_capacity_admission,
    )
    from moonmind.omnigent.activity_ownership import current_delivery_owner
    planned_host_resolver = OmnigentPlannedHostResolver(
        catalog_repository=catalogs,
        host_class_selector=selector,
        artifact_gateway=artifacts,
    )
    realizer = GenericOmnigentHostRealizer(
        request_input_binder=bind_remediation_context_inputs,
        execution_owner=current_delivery_owner,
        runtime_binding_store=runtime_bindings,
        provider_lease_coordinator=OmnigentProviderLeaseCoordinator(
            session_factory=session_factory,
            lease_client=ProviderProfileLeaseClient(TemporalClientAdapter()),
        ),
        credential_provisioning_service=credentials,
        host_lease_repository=host_leases,
        host_runtime=host_runtime,
        planned_host_resolver=planned_host_resolver,
        session_driver=session_driver,
        session_cleanup_service=OmnigentSessionCleanupService(client),
        workspace_publisher=OmnigentWorkspacePublicationService(
            workspace_root,
            artifact_gateway=artifacts,
            repository_credential_service=repository_credentials,
            execution_plan_store=DbExecutionPlanStore(session_factory),
            runtime_binding_store=runtime_bindings,
        ),
        artifact_gateway=artifacts,
        turn_command_service=CanonicalTurnCommandService(
            OmnigentControlPlaneStore(session_factory)
        ),
        # Host, credential, and provider-session teardown shares the canonical
        # cleanup aggregate an admitted turn fences (#3707 §4).
        cleanup_authority=CanonicalCleanupAuthority(
            OmnigentControlPlaneStore(session_factory)
        ),
        host_capacity_admission=host_capacity_admission,
        execution_state_notifier=notify_execution_state,
        # Each run leaves its OAuth profiles' account usage for Settings.
        account_usage_capture=capture_owned_usage,
        host_container_job_cleanup=cancel_host_container_jobs,
    )
    registry = OmnigentExecutionRealizerRegistry()
    registry.register(realizer)

    return GenericOmnigentExecutionServices(
        planned_host_resolver=planned_host_resolver,
        planning_service=planning,
        realizer_registry=registry,
        catalog_service=OmnigentHarnessCatalogService(
            client=client,
            repository=catalogs,
            endpoint_ref="default",
            omnigent_build_digest=resolve_deployed_server_build_digest(),
            observation_overlay=catalog_observation_overlay,
        ),
        runtime_binding_store=runtime_bindings,
        host_lease_repository=host_leases,
        generic_realizer=realizer,
    )


__all__ = [
    "GenericOmnigentExecutionServices",
    "build_generic_omnigent_execution_services",
    "build_omnigent_secret_resolver",
    "close_omnigent_transport_pool",
    "omnigent_transport_pool",
]
