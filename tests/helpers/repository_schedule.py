"""Replay schedule refresh with persistent grants, plans and artifact bytes."""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from api_service.db.models import (
    Base,
    ManagedAgentProviderProfile,
    OmnigentExecutionPlanRecord,
    RecurringWorkflowDefinition,
    TemporalArtifact,
)
from api_service.services import omnigent_execution_plan_service as plans
from api_service.services import recurring_workflows_service as schedules
from api_service.services.omnigent_policies import OmnigentPolicyService
from api_service.services.repository_connections import RepositoryConnectionService
from moonmind.omnigent.harness_platform.stores import SessionExecutionPlanStore
from moonmind.omnigent.host_services.github_credentials import (
    OmnigentGithubCredentialService,
)
from moonmind.schemas.agent_runtime_models import AgentExecutionRequest
from moonmind.security.operator_admission import OperatorAdmission
from moonmind.workflows.temporal.artifacts import (
    ArtifactTransactionOwnership,
    LocalTemporalArtifactStore,
    TemporalArtifactRepository,
    TemporalArtifactService,
)
from tests.artifact_access import access_for_test
from tests.helpers.repository_connections import (
    github_pat_connection,
    github_repository_assignment,
    record_repository_connections,
)
from tests.unit.services.test_omnigent_execution_plan_service import (
    _OPENCODE_ALLOWED_LAUNCH_POLICIES,
    _configure_ready_host_image_pair,
    _policy_snapshot,
    _snapshot,
)

_REPOSITORY = "MoonLadderStudios/MoonMind"
_CONNECTION = "schedule-repository"
_ASSIGNMENT = github_repository_assignment(_CONNECTION, _REPOSITORY)
_OWNER = dict(
    actor_ref="system:deployment",
    principal_ref="system:deployment",
    principal_scope=("system", None),
)
_PROFILE = "provider-opencode-native"


class CountingStore(LocalTemporalArtifactStore):
    def __init__(self, root):
        super().__init__(root)
        self.keys = set()
        self.bytes_written = 0

    def write_bytes(self, storage_key, payload, *, content_type):
        super().write_bytes(storage_key, payload, content_type=content_type)
        self.keys.add(storage_key)
        self.bytes_written += len(payload)


@pytest_asyncio.fixture(name="repository_schedule")
async def repository_schedule_fixture(monkeypatch, tmp_path, record_property):
    _configure_ready_host_image_pair(monkeypatch)
    monkeypatch.setenv(
        "OMNIGENT_IMAGE_REF", "ghcr.io/example/omnigent-server@sha256:" + "b" * 64
    )
    monkeypatch.setenv(
        "OMNIGENT_OPENCODE_HOST_IMAGE_REF",
        "ghcr.io/example/omnigent-host@sha256:" + "7" * 64,
    )
    monkeypatch.setattr(schedules, "_SCHEDULE_PLAN_INPUTS", {})
    policy = "opencode-on-demand@1"
    snapshot = _snapshot(harness="opencode-native", policy=policy, provider_id=_PROFILE)
    snapshot["document"]["tools"] = ["gh"]
    snapshot["allowedLaunchPolicyRefs"] = _OPENCODE_ALLOWED_LAUNCH_POLICIES
    snapshot["document"]["execution"][
        "allowedLaunchPolicyRefs"
    ] = _OPENCODE_ALLOWED_LAUNCH_POLICIES
    monkeypatch.setattr(
        schedules, "resolve_agent_profile_snapshot", AsyncMock(return_value=snapshot)
    )
    monkeypatch.setattr(
        OmnigentPolicyService,
        "resolve_runtime_snapshot",
        AsyncMock(
            return_value=_policy_snapshot(harness="opencode-native", policy=policy)
        ),
    )
    monkeypatch.setattr(
        plans, "_try_load_real_harness_config", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        plans, "resolve_execution_evidence", lambda *_a, **_kw: (None, "uncertified")
    )
    engine = await record_repository_connections(
        monkeypatch,
        tmp_path,
        github_pat_connection(_CONNECTION, "SCHEDULE_PAT"),
        assignments=[_ASSIGNMENT],
    )
    try:
        async with engine.begin() as db:
            await db.run_sync(Base.metadata.create_all)
        yield RepositorySchedule(
            engine, CountingStore(tmp_path / "inputs"), record_property
        )
    finally:
        await engine.dispose()


class RepositorySchedule:
    def __init__(self, engine, store, record_property):
        self.id = None
        self.engine = engine
        self.sessions = async_sessionmaker(engine, expire_on_commit=False)
        self.store = store
        self.record_property = record_property
        self.adapter = SimpleNamespace(
            describe_schedule=AsyncMock(return_value={"schedule": {"action": None}}),
            create_schedule=AsyncMock(),
            update_schedule=AsyncMock(),
            unpause_schedule=AsyncMock(),
        )
        self.broker = OmnigentGithubCredentialService(
            None,
            session_factory=self.sessions,
            artifact_gateway=SimpleNamespace(
                read_repository_access_snapshot=self.read_snapshot
            ),
        )
        self.use = dict(
            request=AgentExecutionRequest(
                agentKind="external",
                agentId="omnigent",
                correlationId="occurrence",
                idempotencyKey="occurrence",
                workspaceSpec={"repository": _REPOSITORY},
            ),
            role="source_read",
            operation="read",
        )

    def artifacts(self, session):
        return TemporalArtifactService(
            TemporalArtifactRepository(session),
            store=self.store,
            transaction_ownership=ArtifactTransactionOwnership.CALLER,
        )

    def service(self, session):
        return schedules.RecurringWorkflowsService(
            session,
            temporal_client_adapter=self.adapter,
            artifact_service=self.artifacts(session),
        )

    async def read_snapshot(self, ref, *, request):
        async with self.sessions() as session:
            _, body = await self.artifacts(session).read(
                artifact_id=ref.removeprefix("artifact:"),
                access=access_for_test("operator"),
            )
            return body

    async def definition(self, session):
        return await session.get(RecurringWorkflowDefinition, self.id)

    async def set_connection_enabled(self, enabled):
        async with self.sessions() as session:
            connections = RepositoryConnectionService(session)
            change = (
                connections.enable_connection
                if enabled
                else connections.disable_connection
            )
            await change(_CONNECTION, request_id=f"enable-{enabled}", **_OWNER)

    async def create(self, enabled, routed):
        async with self.sessions() as session:
            session.add(
                ManagedAgentProviderProfile(
                    profile_id=_PROFILE,
                    runtime_id="opencode",
                    provider_id="opencode-go",
                )
            )
            await session.flush()
            row = await self.service(session).create_definition(
                name="Repository schedule",
                description=None,
                enabled=enabled,
                schedule_type="cron",
                cron="0 * * * *",
                timezone="UTC",
                scope_type="personal",
                scope_ref=None,
                owner_user_id=None,
                policy={},
                agent_profile_selection={"profileId": "profile-opencode-native"},
                actor=OperatorAdmission(via="loopback"),
                target={
                    "workflowType": "MoonMind.UserWorkflow",
                    "initialParameters": {
                        "repository": (
                            _REPOSITORY
                            if routed
                            else {
                                "provider": "git",
                                "connectionRef": _CONNECTION,
                                "repository": {"name": _REPOSITORY},
                            }
                        ),
                        "targetRuntime": "omnigent",
                        "publishMode": "pr",
                        "workflow": {
                            "instructions": "Check the repository.",
                            "skill": {"id": "moonspec-verify"},
                        },
                    },
                },
            )
            self.id = row.id
            self.adapter.create_schedule.assert_awaited_once()
            target = row.target
            root = row.input_artifact_root_id
            binding = target["initialParameters"]["omnigentExecutionPlan"]
            plan = await SessionExecutionPlanStore(session).load(binding["planRef"])
            assert set(plan.payload.resolvedTools["repositoryAccess"]) == {
                "source",
                "collaboration",
                "destination",
            }
            classes = await session.scalars(select(TemporalArtifact.metadata_json))
            assert "omnigent.agent_skill_bundle" in {
                item["artifact_class"] for item in classes
            }
            return deepcopy(target), root, plan

    async def refresh(self):
        async with self.sessions() as session:
            return await self.service(session).refresh_managed_bootstrap_schedules()

    async def counters(self):
        async with self.sessions() as session:
            row = await self.definition(session)
            count = await session.scalar(
                select(func.count()).select_from(OmnigentExecutionPlanRecord)
            )
            return (
                count,
                len(self.store.keys),
                self.store.bytes_written,
                row.version,
                self.adapter.update_schedule.await_count,
            )

    async def sample(self, label):
        before = await self.counters()
        result = await self.refresh()
        assert not result.failures, result.failures
        delta = tuple(b - a for a, b in zip(before, await self.counters()))
        self.record_property(
            label,
            str(dict(zip(("plans", "keys", "bytes", "versions", "updates"), delta))),
        )
        assert result.refreshed == delta[3]
        return delta

    async def check_unchanged(self, label):
        assert await self.sample(label) == (0, 0, 0, 0, 0)

    async def check_replacement(self, label):
        count, keys, size, versions, updates = await self.sample(label)
        assert (count, versions, updates) == (1, 1, 1)
        assert keys > 0 and size > 0

    async def check_convergence(self, *, enabled, routed):
        original, root, plan = await self.create(enabled, routed)
        binding = original["initialParameters"]["omnigentExecutionPlan"]
        samples = [await self.sample(f"pass-{i}") for i in range(1, 5)]
        # Drop process state, connections and service instances. Retain DB and blobs.
        await self.engine.dispose()
        schedules._SCHEDULE_PLAN_INPUTS.clear()
        samples.append(await self.sample("restart"))
        assert samples == [(0, 0, 0, 0, 0)] * 5, samples
        async with self.sessions() as session:
            row = await self.definition(session)
            assert row.enabled is enabled
            assert row.target == original and row.input_artifact_root_id == root
            updated = await RepositoryConnectionService(session).set_assignment(
                _ASSIGNMENT, request_id="replace-grant", **_OWNER
            )
            assert updated.revision == _ASSIGNMENT.revision + 1

        with pytest.raises(ValueError, match="repository assignment changed"):
            await self.broker.acquire_repository_use(plan=plan, **self.use)
        await self.check_replacement("changed")
        await self.check_unchanged("converged")
        async with self.sessions() as session:
            row = await self.definition(session)
            assert row.enabled is enabled
            replacement = row.target["initialParameters"]["omnigentExecutionPlan"]
            assert (
                replacement
                == self.adapter.update_schedule.await_args.kwargs["workflow_input"][
                    "initial_parameters"
                ]["omnigentExecutionPlan"]
            )
            assert (
                replacement["taskInputSnapshotRef"] == binding["taskInputSnapshotRef"]
            )
            assert (
                await SessionExecutionPlanStore(session).load(binding["planRef"])
                == plan
            )
            assert await self.artifacts(session).verified_dependencies(
                root_artifact_id=root, access=access_for_test("operator")
            )
            current = await SessionExecutionPlanStore(session).load(
                replacement["planRef"]
            )
        await self.broker.admitted_repository_identity(
            plan=current, validate_current=True, **self.use
        )
        return current
