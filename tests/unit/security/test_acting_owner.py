"""Background work uses the credentials of the run's owner and no one else's."""

from __future__ import annotations

from types import SimpleNamespace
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
from api_service.services.repository_connections import RepositoryConnectionService
from api_service.services.secrets import SecretsService
from moonmind.provider_profiles.ownership import load_own_profile
from moonmind.security.acting_owner import (
    CredentialOwnerUnavailableError,
    acting_owner,
    current_owner_id,
    workflow_owner_id,
)
from moonmind.security.resource_owner import OPERATOR_OWNER_ID, owner_scope
from moonmind.workflows.executions.repository_contract import (
    RepositoryConnection,
    RepositoryRouteError,
)
from moonmind.workflows.temporal.runtime import managed_api_key_resolve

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
        await connection.execute(sa.text('CREATE TABLE retired_user (id CHAR(32))'))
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
