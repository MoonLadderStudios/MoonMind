"""Create's generic readiness poll: what it reads, and whether it tells the truth.

MoonLadderStudios/MoonMind#5743. The handler runs against stored rows and a real
connection pool, so statements and pool checkouts are counted rather than
assumed. Every offered choice is compared with what product admission does with
the same rows.
"""

import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import event, true, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from api_service.api.routers import omnigent_catalog as catalog
from api_service.db import base as db_base
from api_service.db.models import (
    Base,
    ManagedAgentProviderProfile,
    OmnigentAgentProfile,
    OmnigentAgentProfileVersion,
    OmnigentHarnessCatalogSnapshotRecord,
    OmnigentHarnessTrustRecord,
    OmnigentUpstreamAgentProjection,
    ProviderCredentialSource,
    RuntimeMaterializationMode,
)
from api_service.services import omnigent_execution_plan_service as admission
from api_service.services.omnigent_agent_profile_selection import (
    resolve_agent_profile_snapshot,
)
from api_service.services.omnigent_agent_profile_service import projection_identity
from api_service.services.provider_profile_creation import provider_api_key_strategy
from moonmind.omnigent.harness_platform.catalog import (
    TrustState,
    classify_harness_trust,
    create_catalog_snapshot,
)
from moonmind.omnigent.harness_platform.catalog_service import (
    DbHarnessCatalogRepository,
    HarnessCatalogSyncResult,
)
from moonmind.omnigent.harness_platform.failures import HarnessPlatformError
from tests.artifact_access import access_for_test
from tests.unit.api.routers.test_omnigent_catalog import _set_ready_opencode_image_pair
from tests.unit.services.test_omnigent_execution_plan_service import (  # noqa: F401 - autouse fixture for admission
    _compiler_dependency_owner,
)
from tests.unit.services.test_omnigent_execution_plan_service import (
    _ArtifactService,
    _PlanStore,
    _policy_snapshot,
)

pytestmark = pytest.mark.asyncio

CALLER = SimpleNamespace(id=None)
PROVIDER = "opencode-go-primary"
POLICY = "opencode-on-demand@1"


def snapshot_of(
    *,
    endpoint: str = "default",
    source: int = 0,
    age: timedelta = timedelta(0),
    build: str = "3",
):
    return create_catalog_snapshot(
        endpointRef=endpoint,
        omnigentVersion="0.11.0",
        omnigentBuildDigest="sha256:" + "4" * 64,
        sourceDigest=f"sha256:{source:064x}",
        observedAt=datetime.now(UTC) - age,
        harnesses=[
            {
                "id": "opencode-native",
                "label": "OpenCode",
                "implementation": {
                    "sourceKind": "core",
                    "package": "omnigent",
                    "version": "0.11.0",
                    "digest": "sha256:" + build * 64,
                },
                "capabilities": {
                    "integrationMode": "native-server",
                    "authModel": "own-auth",
                    "interrupt": True,
                    "streaming": True,
                },
            }
        ],
    )


def document_for(snapshot, *, accepted=("opencode-go",)) -> dict:
    harness = snapshot.harnesses[0]
    return {
        "schemaVersion": "moonmind.omnigent-agent-profile.v2",
        "endpointRef": snapshot.endpointRef,
        "source": {
            "kind": "upstream",
            "upstreamId": "opencode-native-ui",
            "upstreamVersion": "1",
            "upstreamSnapshotDigest": "sha256:" + "7" * 64,
        },
        "harness": {
            "id": harness.id,
            "catalogRef": snapshot.catalogRef,
            "implementationRef": harness.implementation.implementation_ref(),
        },
        "credentialSlots": [
            {"id": "primary-model", "acceptedProviderIds": list(accepted)}
        ],
        "allowedLaunchPolicyRefs": [POLICY],
    }


def provider_row(profile_id: str = PROVIDER, **changes) -> ManagedAgentProviderProfile:
    """A connected Profile in the shape saving an OpenCode Go key produces."""

    strategy = provider_api_key_strategy("opencode", "opencode-go")
    return ManagedAgentProviderProfile(
        **{
            "profile_id": profile_id,
            "runtime_id": "opencode",
            "provider_id": "opencode-go",
            "credential_source": ProviderCredentialSource.SECRET_REF,
            "runtime_materialization_mode": RuntimeMaterializationMode.COMPOSITE,
            "auth_state": "connected",
            "enabled": True,
            "credential_generation": 1,
            "secret_refs": {strategy.secret_role: f"env://{strategy.env_key}"},
            "clear_env_keys": list(strategy.clear_env_keys),
            "model_catalog_evidence_json": {"models": ["opencode-go/test-model"]},
            **changes,
        }
    )


class Deployment:
    """Stored profiles and catalogs, polled and admitted like production."""

    def __init__(self, engine, sessions) -> None:
        self.engine = engine
        self.sessions = sessions

    async def add(self, *rows) -> None:
        async with self.sessions() as session:
            session.add_all(rows)
            await session.commit()

    async def set(self, model, *, where=true(), **values) -> None:
        async with self.sessions() as session:
            await session.execute(update(model).where(where).values(**values))
            await session.commit()

    async def store_catalog(self, snapshot, trust=TrustState.core_trusted) -> None:
        harness = snapshot.harnesses[0]
        record = classify_harness_trust(
            harnessId=harness.id,
            implementation=harness.implementation,
            trustState=trust,
        )
        await DbHarnessCatalogRepository(self.sessions).persist(
            HarnessCatalogSyncResult(snapshot, (record,), {})
        )

    async def add_profile(self, profile_id: str, document: dict, **changes) -> None:
        await self.add(
            OmnigentAgentProfile(
                **{
                    "profile_id": profile_id,
                    "display_name": profile_id,
                    "visibility": "public",
                    "state": "active",
                    "active_version": 2,
                    **changes,
                }
            )
        )
        # An older version beside the active one proves the active one is read.
        superseded = {**document, "harness": {"id": "opencode-native"}}
        await self.add(
            *(
                OmnigentAgentProfileVersion(
                    profile_id=profile_id,
                    version=version,
                    digest=f"sha256:{version:064x}",
                    document=body,
                    validation_result={"ready": True},
                )
                for version, body in ((1, superseded), (2, document))
            )
        )

    async def poll(self) -> dict:
        async with self.sessions() as session:
            response = await catalog.get_omnigent_execution_readiness(
                session=session, current_user=CALLER
            )
        return {
            target.agent_profile_ref["profileId"]: target
            for target in response.execution_targets
        }

    async def counted_poll(self) -> tuple[dict, int, int]:
        statements, checkouts = [], []

        def on_statement(_conn, _cursor, statement, *_args):
            statements.append(statement)

        def on_checkout(*_args):
            checkouts.append(1)

        engine = self.engine.sync_engine
        event.listen(engine, "before_cursor_execute", on_statement)
        event.listen(engine, "checkout", on_checkout)
        try:
            targets = await self.poll()
        finally:
            event.remove(engine, "before_cursor_execute", on_statement)
            event.remove(engine, "checkout", on_checkout)
        return targets, len(statements), len(checkouts)

    async def refusal(self, profile_id: str, provider_id: str = PROVIDER) -> str | None:
        """Why product admission refuses this choice, or ``None`` if it admits it."""

        async with self.sessions() as session:
            try:
                snapshot = await resolve_agent_profile_snapshot(
                    session,
                    selection={
                        "profileId": profile_id,
                        "providerProfileRef": provider_id,
                    },
                    consumer_type="workflow",
                    consumer_id="mm:readiness",
                    user=None,
                    persist_usage=False,
                )
                await admission.compile_and_persist_execution_plan(
                    session_factory=None,
                    db_session=session,
                    artifact_service=_ArtifactService(),
                    principal="user-1",
                    workflow_id="mm:readiness",
                    agent_profile_snapshot=snapshot,
                    provider_profile=await session.get(
                        ManagedAgentProviderProfile, provider_id
                    ),
                    initial_parameters={
                        "model": "opencode-go/test-model",
                        "targetRuntime": "omnigent",
                        "publishMode": "none",
                        "maxAttempts": 2,
                        "workflow": {"instructions": "Read the repository."},
                    },
                    authored_request_ref="art_request_1",
                    authored_request_digest="sha256:" + "1" * 64,
                    task_input_snapshot_ref="art_request_1",
                    task_input_snapshot_digest="sha256:" + "1" * 64,
                    execution_plan_store=_PlanStore(object()),
                    access=access_for_test("user-1"),
                )
            except HTTPException as exc:
                return str(exc.detail)
            except HarnessPlatformError as exc:
                return str(exc.code)
        return None


def offers(target, provider_id: str = PROVIDER) -> bool:
    """Whether Create lets the operator submit this target with this Profile."""

    return (
        target is not None
        and target.available
        and provider_id
        in {item["profileId"] for item in target.compatible_provider_profiles}
    )


def reasons(target) -> set[str]:
    return {reason.code for reason in target.gate_reasons}


async def open_deployment(engine, monkeypatch) -> Deployment:
    """Store one connected Provider Profile on a deployment that can launch it."""

    sessions = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    # Reads that bypass the request's session land on this pool and are counted.
    monkeypatch.setattr(db_base, "async_session_maker", sessions)
    _set_ready_opencode_image_pair(monkeypatch)
    monkeypatch.setenv("MOONMIND_OMNIGENT_GENERIC_HOST_ENABLED", "true")
    monkeypatch.setenv("MOONMIND_OMNIGENT_OPENCODE_ENABLED", "true")
    monkeypatch.delenv("MOONMIND_OMNIGENT_RUNTIME_PROVIDER_ROLLBACK", raising=False)

    async def policy(**_kwargs):
        return _policy_snapshot(
            harness="opencode-native",
            policy=POLICY,
            host_image_ref="registry.test/opencode@sha256:" + "6" * 64,
        )

    monkeypatch.setattr(admission, "_resolve_runtime_policy_snapshot", policy)
    stored = Deployment(engine, sessions)
    await stored.add(
        provider_row(),
        OmnigentUpstreamAgentProjection(
            projection_id=projection_identity("default", "opencode-native-ui", "1"),
            endpoint_ref="default",
            bridge_mode="embedded",
            upstream_id="opencode-native-ui",
            upstream_version="1",
            metadata_snapshot={"harness": "opencode-native"},
            available=True,
            compatible=True,
            last_successful_sync_at=datetime.now(UTC),
            last_attempt_at=datetime.now(UTC),
        ),
    )
    return stored


@pytest_asyncio.fixture
async def deployment(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/readiness.db")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    yield await open_deployment(engine, monkeypatch)
    await engine.dispose()


@pytest.mark.parametrize("distinct", ["nothing", "catalogs", "endpoints"])
async def test_ten_profiles_cost_the_same_reads_as_one(deployment, distinct):
    shared = snapshot_of()
    await deployment.store_catalog(shared)
    await deployment.add_profile("p0", document_for(shared))
    targets, statements_for_one, checkouts_for_one = await deployment.counted_poll()
    assert offers(targets["p0"])

    for number in range(1, 10):
        snapshot = shared
        if distinct != "nothing":
            snapshot = snapshot_of(
                source=number,
                endpoint=f"e{number}" if distinct == "endpoints" else "default",
            )
            await deployment.store_catalog(snapshot)
        await deployment.add_profile(f"p{number}", document_for(snapshot))

    targets, statements, checkouts = await deployment.counted_poll()

    assert len(targets) == 10
    assert all(offers(target) for target in targets.values())
    assert statements == statements_for_one
    # The poll reads through the request's own connection, so it cannot wait on
    # the pool for a second one while holding the first.
    assert checkouts == checkouts_for_one == 1


async def test_each_poll_reads_current_trust(deployment):
    snapshot = snapshot_of()
    await deployment.store_catalog(snapshot)
    await deployment.add_profile("p", document_for(snapshot))
    assert offers((await deployment.poll())["p"])
    assert await deployment.refusal("p") is None

    await deployment.set(
        OmnigentHarnessTrustRecord, trust_state=TrustState.blocked.value
    )
    blocked = (await deployment.poll())["p"]
    assert not offers(blocked)
    assert reasons(blocked) == {"harness_catalog_unavailable"}
    assert await deployment.refusal("p") == "OMNIGENT_HARNESS_UNTRUSTED"

    await deployment.set(
        OmnigentHarnessTrustRecord, trust_state=TrustState.core_trusted.value
    )
    assert offers((await deployment.poll())["p"])
    assert await deployment.refusal("p") is None


async def test_freshness_comes_from_the_newest_observation(deployment):
    pinned = snapshot_of(age=timedelta(hours=25))
    await deployment.store_catalog(pinned)
    await deployment.add_profile("p", document_for(pinned))

    stale = (await deployment.poll())["p"]
    assert not offers(stale)
    assert reasons(stale) == {"harness_catalog_unavailable"}
    assert await deployment.refusal("p") == "OMNIGENT_HARNESS_CATALOG_STALE"

    # A newer observation of the same harness renews an old pinned catalog.
    await deployment.store_catalog(snapshot_of(source=1))
    assert offers((await deployment.poll())["p"])
    assert await deployment.refusal("p") is None


async def test_trust_is_not_borrowed_from_another_catalog(deployment):
    """Catalogs are read together but each answers only for its own harness build."""

    pinned = snapshot_of(age=timedelta(minutes=5))
    upgraded = snapshot_of(source=1, build="5")
    await deployment.store_catalog(pinned)
    await deployment.store_catalog(upgraded)
    await deployment.add_profile("pinned", document_for(pinned))
    await deployment.add_profile("upgraded", document_for(upgraded))

    targets = await deployment.poll()

    assert offers(targets["upgraded"])
    assert await deployment.refusal("upgraded") is None
    # Both builds are trusted, but the newest observation no longer reports the
    # pinned one.
    assert not offers(targets["pinned"])
    assert reasons(targets["pinned"]) == {"harness_catalog_unavailable"}
    assert await deployment.refusal("pinned") == "OMNIGENT_HARNESS_UNTRUSTED"


async def test_a_missing_catalog_blocks_only_profiles_that_need_it(deployment):
    stored, absent = snapshot_of(), snapshot_of(source=1)
    await deployment.store_catalog(stored)
    await deployment.add_profile("healthy", document_for(stored))
    await deployment.add_profile("unpinned", document_for(absent))
    await deployment.add_profile(
        "unobserved", {**document_for(stored), "endpointRef": "never-synchronized"}
    )

    targets = await deployment.poll()

    assert offers(targets["healthy"])
    assert await deployment.refusal("healthy") is None
    assert "harness_catalog_unavailable" in reasons(targets["unpinned"])
    assert (
        await deployment.refusal("unpinned") == "OMNIGENT_HARNESS_CATALOG_UNAVAILABLE"
    )
    # No projection exists for that endpoint either, so admission stops earlier.
    assert not offers(targets["unobserved"])
    assert "harness_catalog_unavailable" in reasons(targets["unobserved"])


@pytest.mark.parametrize("damage", ["snapshot", "trust"])
async def test_an_invalid_catalog_blocks_only_profiles_that_need_it(
    deployment, caplog, damage
):
    """One unreadable row must not fail the poll for every other Profile."""

    damaged = snapshot_of(source=1, age=timedelta(minutes=5), build="5")
    healthy = snapshot_of()
    await deployment.store_catalog(damaged)
    await deployment.store_catalog(healthy)
    await deployment.add_profile("damaged", document_for(damaged))
    await deployment.add_profile("healthy", document_for(healthy))
    if damage == "snapshot":
        await deployment.set(
            OmnigentHarnessCatalogSnapshotRecord,
            where=OmnigentHarnessCatalogSnapshotRecord.catalog_ref
            == damaged.catalogRef,
            snapshot_json={"harnesses": "not a catalog"},
        )
    else:
        await deployment.set(
            OmnigentHarnessTrustRecord,
            where=OmnigentHarnessTrustRecord.implementation_ref
            == document_for(damaged)["harness"]["implementationRef"],
            trust_state="undecided",
        )

    with caplog.at_level(logging.WARNING):
        targets = await deployment.poll()

    assert offers(targets["healthy"])
    assert await deployment.refusal("healthy") is None
    assert not offers(targets["damaged"])
    assert "harness_catalog_unavailable" in reasons(targets["damaged"])
    assert await deployment.refusal("damaged") == "OMNIGENT_HARNESS_CATALOG_UNAVAILABLE"
    assert damaged.catalogRef in caplog.text


async def test_an_invalid_newest_observation_is_not_replaced_by_an_older_one(
    deployment,
):
    pinned, newest = snapshot_of(age=timedelta(minutes=5)), snapshot_of(source=1)
    await deployment.store_catalog(pinned)
    await deployment.store_catalog(newest)
    await deployment.add_profile("p", document_for(pinned))
    assert offers((await deployment.poll())["p"])

    await deployment.set(
        OmnigentHarnessCatalogSnapshotRecord,
        where=OmnigentHarnessCatalogSnapshotRecord.catalog_ref == newest.catalogRef,
        snapshot_json=[],
    )

    target = (await deployment.poll())["p"]
    assert not offers(target)
    assert "harness_catalog_unavailable" in reasons(target)
    assert await deployment.refusal("p") == "OMNIGENT_HARNESS_CATALOG_UNAVAILABLE"


@pytest.mark.parametrize(
    "damage", [{"credentialSlots": "not slots"}, {"unknownSection": {}}]
)
async def test_an_invalid_profile_document_is_not_offered(deployment, damage):
    """The v1 decoder must not turn a broken v2 document into a usable one."""

    snapshot = snapshot_of()
    await deployment.store_catalog(snapshot)
    await deployment.add_profile("healthy", document_for(snapshot))
    await deployment.add_profile("invalid", {**document_for(snapshot), **damage})

    targets = await deployment.poll()

    assert set(targets) == {"healthy"}
    assert offers(targets["healthy"])
    assert "valid profile document" in await deployment.refusal("invalid")


async def test_hidden_profiles_are_neither_offered_nor_read(deployment):
    """Admission owns Provider Profile ownership; visibility only hides a target."""

    mine, theirs = snapshot_of(age=timedelta(minutes=5)), snapshot_of(source=1)
    await deployment.store_catalog(mine)
    await deployment.add_profile("public", document_for(mine))
    await deployment.add_profile(
        "theirs", document_for(theirs), visibility="private", owner_id=uuid4()
    )
    await deployment.add(provider_row("their-provider", owner_id=str(uuid4())))

    loaded = []

    def on_execute(_conn, _cursor, _statement, parameters, *_args):
        loaded.append(str(parameters))

    event.listen(deployment.engine.sync_engine, "before_cursor_execute", on_execute)
    try:
        targets = await deployment.poll()
    finally:
        event.remove(deployment.engine.sync_engine, "before_cursor_execute", on_execute)

    assert set(targets) == {"public"}
    assert not any(theirs.catalogRef in parameters for parameters in loaded)
    assert offers(targets["public"])
    assert not offers(targets["public"], "their-provider")
    assert await deployment.refusal("public") is None
    assert "not enabled or compatible" in await deployment.refusal(
        "public", "their-provider"
    )


async def test_each_poll_reads_current_rollout(deployment, monkeypatch):
    snapshot = snapshot_of()
    await deployment.store_catalog(snapshot)
    await deployment.add_profile("p", document_for(snapshot))
    assert offers((await deployment.poll())["p"])

    monkeypatch.setenv(
        "MOONMIND_OMNIGENT_RUNTIME_PROVIDER_ROLLBACK", "stop_all_new_omnigent_work"
    )
    stopped = (await deployment.poll())["p"]
    assert not offers(stopped)
    assert "runtime_provider_rollout_unavailable" in reasons(stopped)
    assert stopped.compatible_provider_profiles == []
    assert await deployment.refusal("p") is not None

    monkeypatch.delenv("MOONMIND_OMNIGENT_RUNTIME_PROVIDER_ROLLBACK")
    assert offers((await deployment.poll())["p"])
    assert await deployment.refusal("p") is None


async def test_an_incompatible_provider_is_not_offered(deployment):
    snapshot = snapshot_of()
    await deployment.store_catalog(snapshot)
    await deployment.add_profile("accepts", document_for(snapshot))
    await deployment.add_profile("other", document_for(snapshot, accepted=("zai",)))

    targets = await deployment.poll()

    assert offers(targets["accepts"])
    assert await deployment.refusal("accepts") is None
    assert not offers(targets["other"])
    assert reasons(targets["other"]) == {
        "compatible_provider_profile_unavailable",
        "host_class_unavailable",
    }
    assert "not enabled or compatible" in await deployment.refusal("other")

    # A Profile disabled after one poll is gone from the next.
    await deployment.set(ManagedAgentProviderProfile, enabled=False)
    assert not offers((await deployment.poll())["accepts"])
    assert await deployment.refusal("accepts") is not None
