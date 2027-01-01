"""Background work uses the credentials of the run's owner and no one else's."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import pytest_asyncio
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker
from temporalio import activity

from api_service.db import base as db_base
from api_service.db.models import (
    Base,
    ManagedAgentProviderProfile,
    MoonMindWorkflowState,
    TemporalExecutionCanonicalRecord,
    TemporalExecutionOwnerType,
    TemporalWorkflowType,
)
from api_service.services import assessment_authorizations
from api_service.services.assessment_runtime_readiness import (
    check_assessment_runtime_readiness,
)
from api_service.services.repository_connections import RepositoryConnectionService
from api_service.services.secrets import SecretsService
from moonmind.auth.resolvers import db_resolver
from moonmind.provider_profiles.ownership import load_own_profile
from moonmind.schemas.container_job_models import (
    ContainerJobBackendError,
    ContainerJobFailureClass,
)
from moonmind.security.acting_owner import (
    CredentialOwnerUnavailableError,
    acting_owner,
    current_owner_id,
    workflow_owner_id,
)
from moonmind.security.resource_owner import OPERATOR_OWNER_ID, owner_scope
from moonmind.security.workload_profiles import AdmittedAssessmentScope
from moonmind.workflows.executions.repository_contract import (
    RepositoryConnection,
    RepositoryRouteError,
)
from moonmind.workflows.temporal import worker_runtime
from moonmind.workflows.temporal.runtime import managed_api_key_resolve
from moonmind.workflows.temporal.runtime.registry_auth_resolve import (
    resolve_registry_pull_credentials,
)
from tests.unit.services import test_assessment_runtime_readiness as readiness_cases
from tests.unit.workflows.temporal import (
    test_container_job_workload_credentials as container_jobs,
)

pytestmark = pytest.mark.asyncio

ALICE = str(uuid4())
BOB = str(uuid4())
RETIRED = uuid4()


@pytest_asyncio.fixture
async def runs(tmp_path, monkeypatch):
    """Recorded runs, and the parents and attributes Temporal would describe."""

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/owners.db")
    maker = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
        # The archive an account-era deployment keeps after its conversion.
        await connection.execute(sa.text("CREATE TABLE retired_user (id CHAR(32))"))
        await connection.execute(
            sa.text("INSERT INTO retired_user VALUES (:id)"), {"id": RETIRED.hex}
        )
    monkeypatch.setattr(db_base, "async_session_maker", maker)
    current = SimpleNamespace(workflow_id="", described={})

    def handle(workflow_id, **_):
        async def describe():
            parent_id, attributes = current.described[workflow_id]
            return SimpleNamespace(parent_id=parent_id, search_attributes=attributes)

        return SimpleNamespace(describe=describe)

    monkeypatch.setattr(activity, "in_activity", lambda: bool(current.workflow_id))
    monkeypatch.setattr(
        activity, "info", lambda: SimpleNamespace(workflow_id=current.workflow_id)
    )
    monkeypatch.setattr(
        activity, "client", lambda: SimpleNamespace(get_workflow_handle=handle)
    )

    async def record(workflow_id, owner_type, owner_id):
        async with maker() as session:
            session.add(
                TemporalExecutionCanonicalRecord(
                    workflow_id=workflow_id,
                    run_id=f"run-{workflow_id}",
                    namespace="default",
                    workflow_type=TemporalWorkflowType.USER_WORKFLOW,
                    owner_type=owner_type,
                    owner_id=owner_id,
                    state=MoonMindWorkflowState.EXECUTING,
                    entry="user_workflow",
                )
            )
            await session.commit()

    await record("alice-run", TemporalExecutionOwnerType.USER, ALICE)
    await record("bob-run", TemporalExecutionOwnerType.USER, BOB)
    await record("system-run", TemporalExecutionOwnerType.SYSTEM, "system")
    await record("retired-run", TemporalExecutionOwnerType.USER, str(RETIRED))
    yield SimpleNamespace(
        maker=maker,
        described=current.described,
        enter=lambda workflow_id: setattr(current, "workflow_id", workflow_id),
    )
    await engine.dispose()


async def test_an_activity_acts_for_the_owner_of_its_run(runs):
    runs.described.update(
        {
            # An agent step below a recorded run, and a scheduled run that only
            # its search attributes describe.
            "alice-step": ("alice-child", {}),
            "alice-child": ("alice-run", {}),
            "bob-scheduled": (
                None,
                {"mm_owner_type": ["user"], "mm_owner_id": [BOB]},
            ),
            "maintenance": (None, {}),
        }
    )
    owners = {}
    for workflow_id in (
        "alice-run",
        "alice-step",
        "bob-scheduled",
        "system-run",
        "retired-run",
        "maintenance",
    ):
        runs.enter(workflow_id)
        owners[workflow_id] = await current_owner_id()
    assert owners == {
        "alice-run": ALICE,
        "alice-step": ALICE,
        "bob-scheduled": BOB,
        "system-run": OPERATOR_OWNER_ID,
        # Their credentials became the operator's with the conversion.
        "retired-run": OPERATOR_OWNER_ID,
        "maintenance": OPERATOR_OWNER_ID,
    }


async def test_an_unreadable_owner_lends_no_ones_credentials(runs):
    runs.enter("unknown-step")  # Temporal cannot describe it.
    with pytest.raises(CredentialOwnerUnavailableError, match="unknown-step"):
        await current_owner_id()


async def test_the_api_reads_a_runs_owner_from_its_record(runs):
    assert await workflow_owner_id("alice-run") == ALICE
    assert await workflow_owner_id("no-such-run") == OPERATOR_OWNER_ID


async def test_a_run_reads_its_owners_secret_and_profile(runs):
    async with runs.maker() as session:
        for owner in (ALICE, BOB, OPERATOR_OWNER_ID):
            with acting_owner(owner):
                await SecretsService.create_secret(
                    session, "shared-name", f"value-of-{owner}", owner_id=owner
                )
        session.add(
            ManagedAgentProviderProfile(
                profile_id="alice-claude",
                owner_id=ALICE,
                runtime_id="claude_code",
                provider_id="anthropic",
            )
        )
        await session.commit()

    values, profiles = {}, {}
    for workflow_id in ("alice-run", "bob-run", "system-run"):
        runs.enter(workflow_id)
        async with runs.maker() as session:
            values[workflow_id] = await SecretsService.get_secret(
                session, "shared-name"
            )
            profile = await load_own_profile(session, "alice-claude")
            profiles[workflow_id] = profile is not None
    assert values == {
        "alice-run": f"value-of-{ALICE}",
        "bob-run": f"value-of-{BOB}",
        "system-run": f"value-of-{OPERATOR_OWNER_ID}",
    }
    assert profiles == {"alice-run": True, "bob-run": False, "system-run": False}


async def test_a_run_reaches_only_its_owners_github_connection(runs):
    scope_type, scope_ref = owner_scope(ALICE)
    async with runs.maker() as session:
        with acting_owner(ALICE):
            await RepositoryConnectionService(session).create_connection(
                RepositoryConnection.model_validate(
                    {
                        "schemaVersion": "moonmind.repository-connection.v1",
                        "id": "alice-github",
                        "provider": "git",
                        "displayName": "Alice",
                        "endpointRef": "https://github.com",
                        "hostingService": "github",
                        "githubOwner": "example",
                        "allowedOperations": ["read"],
                        "clientPolicy": {
                            "pinnedVersion": "2.46.0",
                            "toolBundleRef": "repository-client:git-system",
                            "executableSha256": "sha256:git",
                        },
                        "credential": {
                            "source": "secret_ref",
                            "credentialRef": {
                                "provider": "managed",
                                "key": "shared-name",
                            },
                        },
                        "lifecycle": "active",
                        "policyRevision": 1,
                        "credentialRevision": 1,
                        "ownership": {
                            "ownerRef": ALICE,
                            "scopeType": scope_type,
                            "scopeRef": scope_ref,
                            "allowedPrincipalRefs": [ALICE],
                        },
                    }
                ),
                actor_ref=ALICE,
                request_id="create-alice",
                principal_ref=ALICE,
                principal_scope=(scope_type, scope_ref),
            )
            await session.commit()
    load = managed_api_key_resolve.load_repository_connection_for_launch

    runs.enter("alice-run")
    assert (await load("alice-github", repository="example/project")).id == (
        "alice-github"
    )
    answers = []
    runs.enter("bob-run")
    for connection_ref in ("alice-github", "no-such-connection"):
        with pytest.raises(RepositoryRouteError) as refused:
            await load(connection_ref, repository="example/project")
        answers.append(str(refused.value).replace(connection_ref, "<id>"))
    assert answers[0] == answers[1]


async def _store(runs, owner: str, **secrets: str) -> None:
    async with runs.maker() as session:
        for slug, value in secrets.items():
            await SecretsService.create_secret(
                session, slug.replace("_", "-"), value, owner_id=owner
            )


async def test_a_container_job_spends_only_its_launching_runs_credentials(
    runs, tmp_path, monkeypatch
):
    """A run's scope names the credentials; the job's own workflow has no record."""

    monkeypatch.setattr(worker_runtime, "get_async_session_context", runs.maker)
    runs.described["container-job"] = (None, {})
    runs.enter("container-job")
    admitted = container_jobs.scope().model_dump(mode="json", by_alias=True)
    admitted["grants"][0]["revision"] = 1

    async def launch(workflow_id, name):
        job = container_jobs.Fixture(
            tmp_path / name, admitted=AdmittedAssessmentScope.model_validate(admitted)
        )
        job.backend._resolve_secret = worker_runtime._container_job_secret_resolver()
        job.request.request.source.workflow_id = workflow_id
        await job.backend.create_container(job.request)
        return (
            job.sts.calls[0]["source"]["accessKeyId"],
            (job.credential_root() / "env").read_text(),
        )

    source = {"accessKeyId": "operator-key", "secretAccessKey": "fixture"}
    await _store(
        runs, OPERATOR_OWNER_ID, aws_audit=json.dumps(source), app_login="operator-app"
    )
    assert await launch("system-run", "operator") == (
        "operator-key",
        "APP_LOGIN=operator-app\n",
    )
    with pytest.raises(ContainerJobBackendError) as refused:
        await launch("bob-run", "foreign")
    assert refused.value.failure_class is ContainerJobFailureClass.CREDENTIAL_UNRESOLVED

    source["accessKeyId"] = "bob-key"
    await _store(runs, BOB, aws_audit=json.dumps(source), app_login="bob-app")
    assert await launch("bob-run", "own") == ("bob-key", "APP_LOGIN=bob-app\n")


async def test_assessment_readiness_reads_the_credentials_its_jobs_will_use(
    runs, monkeypatch
):
    async def ready(parameters, settings):
        scope = parameters.get("assessmentScope")
        monkeypatch.setattr(
            assessment_authorizations,
            "canonical_assessment_scope",
            AsyncMock(
                return_value=scope and AdmittedAssessmentScope.model_validate(scope)
            ),
        )
        async with runs.maker() as session:
            result = await check_assessment_runtime_readiness(
                parameters,
                owner={"principalId": "operator", "principalType": "user"},
                workflow_id="bob-run",
                run_id="run",
                backend=SimpleNamespace(
                    _settings=settings,
                    assessment_readiness=AsyncMock(
                        return_value={
                            "status": "ready",
                            "diagnostics": [],
                            "checks": [],
                        }
                    ),
                ),
                session=session,
            )
        return result["status"]

    cloud, cloud_settings = readiness_cases.cloud_parameters()
    registry, registry_settings = readiness_cases.registry_parameters(
        monkeypatch, "db://registry-login"
    )
    credential = cloud["assessmentScope"]["grants"][0]["ref"].removeprefix("db://")
    cloud["assessmentScope"]["grants"][0]["revision"] = 1
    await _store(
        runs, OPERATOR_OWNER_ID, **{credential: "fixture", "registry-login": "u:p"}
    )
    runs.enter("bob-run")
    # A deployment grant names the registry credential; Bob's scope names the other.
    assert await ready(registry, registry_settings) == "ready"
    assert await ready(cloud, cloud_settings) == "blocked"
    await _store(runs, BOB, **{credential: "fixture"})
    assert await ready(cloud, cloud_settings) == "ready"


async def test_a_granted_registry_credential_is_the_deployments(runs, monkeypatch):
    monkeypatch.setattr(db_resolver, "async_session_maker", runs.maker)
    await _store(runs, OPERATOR_OWNER_ID, registry_login="robot:fixture")
    await _store(runs, BOB, registry_login="bob:fixture")
    runs.enter("bob-run")
    credential = await resolve_registry_pull_credentials("db://registry-login")
    assert credential.username == "robot"


async def test_strict_owner_never_falls_back_to_the_operator(runs):
    assert await workflow_owner_id("alice-run", require_user=True) == ALICE
    assert await workflow_owner_id("bob-run", require_user=True) == BOB
    for run in ("no-such-run", "system-run", "retired-run", ""):
        with pytest.raises(CredentialOwnerUnavailableError):
            await workflow_owner_id(run, require_user=True)


async def test_enrollment_snapshot_cannot_select_another_owners_volume(runs):
    from api_service.services.provider_profile_service import guided_oauth_volume_ref
    from moonmind.omnigent.credential_materializers import load_profile_credential_home
    from moonmind.omnigent.harness_platform.failures import HarnessPlatformError
    from moonmind.omnigent.harness_platform.materializers import ClaudeEnrollmentHome

    homes = {}
    async with runs.maker() as session:
        for name, owner in (("alice", ALICE), ("bob", BOB)):
            profile_id = f"{name}-claude"
            volume = guided_oauth_volume_ref(runtime_id="claude_code", profile_id=profile_id)
            home = ClaudeEnrollmentHome(
                volumeRef=volume,
                targetPath="/home/app/claude-auth",
                credentialGeneration=1,
            )
            homes[name] = home
            session.add(ManagedAgentProviderProfile(
                profile_id=profile_id, owner_id=owner, runtime_id="claude_code",
                provider_id="anthropic", volume_ref=volume, volume_mount_path=home.targetPath,
            ))
        await session.commit()
    for name, owner, other in (("alice", ALICE, "bob"), ("bob", BOB, "alice")):
        with acting_owner(owner):
            actual = await load_profile_credential_home(
                runs.maker, profile_id=f"{name}-claude", credential_generation=1,
                selected_home=homes[name],
            )
            assert actual.volume_ref == homes[name].volumeRef
            with pytest.raises(HarnessPlatformError, match="owner's credential home"):
                await load_profile_credential_home(
                    runs.maker, profile_id=f"{name}-claude", credential_generation=1,
                    selected_home=homes[other],
                )
            with pytest.raises(HarnessPlatformError, match="disappeared"):
                await load_profile_credential_home(
                    runs.maker, profile_id=f"{other}-claude", credential_generation=1,
                    selected_home=homes[other],
                )
