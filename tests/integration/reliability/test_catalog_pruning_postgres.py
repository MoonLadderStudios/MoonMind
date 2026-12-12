"""Retained catalog history, concurrent publication and healthy API refreshes."""

import asyncio
import importlib
import json
from itertools import batched
from time import perf_counter
from types import SimpleNamespace

import httpx
import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import Index, MetaData, delete, event, insert, select, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import IntegrityError

from api_service import main
from api_service.db.models import (
    OmnigentAgentProfile,
    OmnigentAgentProfileVersion,
    OmnigentCatalogPruneCursor,
    OmnigentExecutionPlanRecord as Plan,
    OmnigentHarnessCatalogSnapshotRecord as Snapshot,
    OmnigentHarnessTrustRecord,
    OmnigentUpstreamAgentProjection,
)
from moonmind.omnigent import production
from moonmind.omnigent.harness_platform.catalog_service import (
    DbHarnessCatalogRepository,
    InMemoryHarnessCatalogRepository,
    OmnigentHarnessCatalogService,
)
from moonmind.omnigent.harness_platform.execution_plan import (
    create_execution_plan_envelope,
)
from moonmind.omnigent.harness_platform.stores import (
    DbExecutionPlanStore,
    SessionExecutionPlanStore,
)
from moonmind.workflows.temporal import worker_code_identity
from tests.support.isolated_postgres import isolated_postgres
from tests.unit.omnigent.test_generic_platform_production_services import _plan
from tests.unit.omnigent.test_harness_catalog_repository import (
    _BUILD_DIGEST,
    _Clock,
    _FakeInventoryClient,
)

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.integration,
    pytest.mark.reliability_journey,
]


def _previous_tables():
    metadata = MetaData()
    for model in (
        Snapshot,
        OmnigentHarnessTrustRecord,
        OmnigentAgentProfile,
        OmnigentAgentProfileVersion,
    OmnigentCatalogPruneCursor,
        OmnigentUpstreamAgentProjection,
        Plan,
    ):
        table = model.__table__.to_metadata(metadata)
        for index in list(table.indexes):
            if "catalog" in index.name:
                table.indexes.remove(index)
    Index(
        "ix_omnigent_catalog_endpoint_observed",
        metadata.tables[Snapshot.__tablename__].c.endpoint_ref,
        metadata.tables[Snapshot.__tablename__].c.observed_at,
    )
    # The plan migration stores JSONB, unlike the portable ORM default.
    metadata.tables[Plan.__tablename__].c.payload_json.type = JSONB()
    return list(metadata.tables.values())


def _upgrade(connection):
    migration = importlib.import_module(
        "api_service.migrations.versions.423_catalog_pruning"
    )
    with Operations.context(MigrationContext.configure(connection)):
        migration.upgrade()


class _Inventory(_FakeInventoryClient):
    async def list_agents(self):
        # No built-in profile installation or external policy dependencies.
        return []


def _service(repository, clock, endpoint="default"):
    return OmnigentHarnessCatalogService(
        client=_Inventory(),
        repository=repository,
        endpoint_ref=endpoint,
        omnigent_build_digest=_BUILD_DIGEST,
        clock=clock.tick,
    )


def _plan_for(snapshot, variant=0):
    payload = _plan(f"opencode-go/model-{variant}").payload.model_dump(
        by_alias=True, mode="json"
    )
    payload.update(
        endpointRef=snapshot.endpointRef,
        harnessCatalogRef=snapshot.catalogRef,
        harnessImplementationRef=(
            snapshot.harnesses[0].implementation.implementation_ref()
        ),
    )
    return create_execution_plan_envelope(payload)


async def _seed(db, count, clock, endpoint="default"):
    service = _service(InMemoryHarnessCatalogRepository(), clock, endpoint)
    snapshots = [(await service.synchronize()).snapshot for _ in range(count)]
    await db.execute(
        insert(Snapshot),
        [
            dict(
                catalog_ref=s.catalogRef,
                endpoint_ref=s.endpointRef,
                observed_at=s.observedAt,
                omnigent_version=s.omnigentVersion,
                omnigent_build_digest=s.omnigentBuildDigest,
                source_digest=s.sourceDigest,
                snapshot_json=s.model_dump(mode="json", by_alias=True),
            )
            for s in snapshots
        ],
    )
    return snapshots


async def test_publication_and_pruning_in_both_commit_orders(monkeypatch):
    async with isolated_postgres(_previous_tables()) as sessions:
        async with sessions.begin() as db:
            snapshots = await _seed(db, 53, _Clock())
            await (await db.connection()).run_sync(_upgrade)
        repository = DbHarnessCatalogRepository(sessions)
        early, late, profile = snapshots[:3]
        async with sessions() as writer, sessions() as pruner:
            await SessionExecutionPlanStore(writer).persist(_plan_for(early))
            writer.add(OmnigentAgentProfile(profile_id="p", display_name="p"))
            await writer.flush()
            writer.add(
                OmnigentAgentProfileVersion(
                    profile_id="p",
                    version=1,
                    digest="a" * 64,
                    document={"harness": {"catalogRef": profile.catalogRef}},
                )
            )
            await writer.flush()
            # The pruner must skip both uncommitted owners without waiting.
            # Pause its commit with the third row deleted but still locked.
            commit = pruner.commit
            monkeypatch.setattr(pruner, "commit", pruner.flush)
            await asyncio.wait_for(
                repository._prune_observations(pruner, endpoint_ref="default"), 5
            )
            assert await pruner.get(Snapshot, late.catalogRef) is None
            assert await pruner.get(Snapshot, early.catalogRef) is not None
            assert await pruner.get(Snapshot, profile.catalogRef) is not None
            await writer.commit()

            pid = await writer.scalar(text("SELECT pg_backend_pid()"))
            publication = asyncio.create_task(
                SessionExecutionPlanStore(writer).persist(_plan_for(late))
            )
            try:
                async with asyncio.timeout(5):
                    while not await pruner.scalar(
                        text("SELECT pg_backend_pid() = ANY(pg_blocking_pids(:pid))"),
                        {"pid": pid},
                    ):
                        assert not publication.done()
                        await asyncio.sleep(0.01)
                await commit()
                with pytest.raises(
                    IntegrityError, match="Missing Omnigent harness catalog"
                ):
                    await asyncio.wait_for(publication, 5)
            finally:
                publication.cancel()
                await asyncio.gather(publication, return_exceptions=True)
                await writer.rollback()

        async with sessions() as db:
            await repository._prune_observations(db, endpoint_ref="default")
        assert (await repository.load(early.catalogRef)).snapshot == early
        assert (await repository.load(profile.catalogRef)).snapshot == profile
        store = DbExecutionPlanStore(sessions)
        assert await store.load(_plan_for(early).planRef) == _plan_for(early)
        assert await store.load(_plan_for(late).planRef) is None
        assert await repository.load(late.catalogRef) is None


async def test_interrupted_page_retries_from_its_committed_position(caplog):
    clock = _Clock()
    async with isolated_postgres(_previous_tables()) as sessions:
        async with sessions.begin() as db:
            snapshots = await _seed(db, 125, clock)
            await (await db.connection()).run_sync(_upgrade)
            # Fail after the page's DELETE, when saving the cursor.
            await db.execute(
                text(
                    "ALTER TABLE omnigent_catalog_prune_cursors "
                    "ADD CONSTRAINT interrupted CHECK (false)"
                )
            )

        repo = DbHarnessCatalogRepository(sessions)
        fresh = await _service(repo, clock).synchronize()
        assert "interrupted" in caplog.text
        assert (await repo.latest("default")).snapshot == fresh.snapshot
        async with sessions.begin() as db:
            assert await db.get(OmnigentCatalogPruneCursor, "default") is None
            assert set(await db.scalars(select(Snapshot.catalog_ref))) == {
                s.catalogRef for s in snapshots + [fresh.snapshot]
            }
            await db.execute(
                text(
                    "ALTER TABLE omnigent_catalog_prune_cursors "
                    "DROP CONSTRAINT interrupted"
                )
            )

        for _ in range(2):
            async with sessions() as db:
                await DbHarnessCatalogRepository(sessions)._prune_observations(
                    db, endpoint_ref="default"
                )
        async with sessions() as db:
            assert await db.get(OmnigentCatalogPruneCursor, "default") is None
            assert set(await db.scalars(select(Snapshot.catalog_ref))) == {
                s.catalogRef for s in snapshots[-49:] + [fresh.snapshot]
            }


def _nodes(node):
    yield node
    for child in node.get("Plans", []):
        yield from _nodes(child)


async def _measure_refresh(sessions, client):
    queries = []
    engine = sessions.kw["bind"]

    def capture(conn, cursor, sql, params, context, many):
        if sql.startswith(("SELECT", "DELETE")) and Snapshot.__tablename__ in sql:
            queries.append((sql, params, cursor.rowcount))

    async def refresh():
        start = perf_counter()
        assert await main._sync_omnigent_harness_catalog()
        return (perf_counter() - start) * 1000

    async def health():
        start = perf_counter()
        response = await client.get("/healthz")
        assert response.status_code == 200 and response.json()["db"] == "connected"
        return (perf_counter() - start) * 1000

    event.listen(engine.sync_engine, "after_cursor_execute", capture)
    try:
        async with asyncio.timeout(5):
            elapsed, http = await asyncio.gather(refresh(), health())
    finally:
        event.remove(engine.sync_engine, "after_cursor_execute", capture)

    # Replay the exact SQL and parameters separately, rolling back any writes.
    # This keeps EXPLAIN overhead out of the HTTP and maintenance timings.
    fetched = hits = reads = probes = 0
    visited = plan_hits = plan_reads = 0
    async with engine.connect() as conn:
        for sql, params, rowcount in queries:
            if sql.startswith("SELECT"):
                assert rowcount >= 0
                fetched += rowcount
            result = await conn.exec_driver_sql(
                "EXPLAIN (ANALYZE, BUFFERS, TIMING OFF, FORMAT JSON) " + sql,
                params,
            )
            root = result.scalar_one()[0]["Plan"]
            hits += root["Shared Hit Blocks"]
            reads += root["Shared Read Blocks"]
            for node in _nodes(root):
                if node.get("Relation Name") == Snapshot.__tablename__:
                    visited += node["Actual Loops"] * (
                        node["Actual Rows"] + node.get("Rows Removed by Filter", 0)
                    )
                if node.get("Relation Name") == Plan.__tablename__:
                    assert "Index" in node["Node Type"]
                    assert node["Actual Rows"] <= 1
                    plan_hits += node["Shared Hit Blocks"]
                    plan_reads += node["Shared Read Blocks"]
                    probes += node["Actual Loops"]
    assert 0 < probes <= 64
    assert 0 < fetched <= 2 * 64 + 4
    return dict(
        fetched=fetched,
        observationsVisited=visited,
        probes=probes,
        sharedHits=hits,
        sharedReads=reads,
        planHits=plan_hits,
        planReads=plan_reads,
        refreshMs=round(elapsed, 2),
        healthMs=round(http, 2),
    )


async def _seed_plans(db, snapshots, count):
    # Several plans can depend on the same snapshot. Keep one single-owner
    # reference behind the first page boundary to release after the first pass.
    plans = [_plan_for(s) for s in snapshots]
    plans.extend(
        _plan_for(snapshots[0], i + 1) for i in range(count - len(snapshots))
    )
    for batch in batched(plans, 256):
        await db.execute(
            insert(Plan),
            [
                dict(
                    plan_ref=p.planRef,
                    schema_version=p.schemaVersion,
                    payload_json=p.payload.model_dump(by_alias=True, mode="json"),
                    harness_id=p.payload.harnessId,
                    harness_implementation_ref=p.payload.harnessImplementationRef,
                    host_class_ref=p.payload.hostClassRef,
                    launch_policy_ref=p.payload.launchPolicyRef,
                    execution_realizer_ref=p.payload.executionRealizerRef,
                )
                for p in batch
            ],
        )
    return plans


@pytest.mark.parametrize("size, plan_count", [(256, 512), (4096, 9152)])
async def test_healthy_refresh_on_retained_history(size, plan_count, monkeypatch):
    clock = _Clock()
    async with isolated_postgres(_previous_tables()) as sessions:
        async with sessions.begin() as db:
            snapshots = await _seed(db, size, clock)
            other = await _seed(db, 55, clock, "secondary")
            plans = await _seed_plans(db, snapshots + other[:1], plan_count)
            await db.execute(text("ANALYZE omnigent_harness_catalog_snapshots"))
            start = perf_counter()
            await (await db.connection()).run_sync(_upgrade)
            upgrade_ms = round((perf_counter() - start) * 1000, 2)
            print("catalog upgrade", size, plan_count, upgrade_ms, "ms")

        repo = DbHarnessCatalogRepository(sessions)
        monkeypatch.setenv("OMNIGENT_ENABLED", "true")
        monkeypatch.setenv("OMNIGENT_SERVER_URL", "http://unused.invalid")
        monkeypatch.setenv("OMNIGENT_GENERIC_HOST_ENABLED", "true")
        monkeypatch.setattr(main, "get_async_session_context", sessions)
        monkeypatch.setattr(
            main.app.state, "single_user_conversion", {"published": True}, raising=False
        )
        monkeypatch.setattr(worker_code_identity, "readiness_urls_from_env", lambda: [])
        monkeypatch.setattr(
            production,
            "build_generic_omnigent_execution_services",
            lambda **kwargs: SimpleNamespace(catalog_service=_service(repo, clock)),
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="http://test"
        ) as client:
            previous = snapshots[-1]
            for iteration in range(3):
                sample = await _measure_refresh(sessions, client)
                print("catalog pass", size, iteration, json.dumps(sample))
                # The small fixture may use sequential scans for tiny tables.
                # A single traversal of the large history exceeds this budget.
                assert sample["observationsVisited"] < 1024
                latest = (await repo.latest("default")).snapshot
                assert latest.observedAt > previous.observedAt
                assert latest.sourceDigest == previous.sourceDigest
                previous = latest
                if iteration == 0:
                    # Release a pin behind the cursor. Publish no new plans.
                    released = plans.pop(size - 60)
                    async with sessions.begin() as db:
                        await db.execute(
                            delete(Plan).where(Plan.plan_ref == released.planRef)
                        )

        for _ in range(size // 64 + 2):
            if await repo.load(released.payload.harnessCatalogRef) is None:
                break
            await _service(repo, clock).synchronize()
        assert await repo.load(released.payload.harnessCatalogRef) is None
        async with sessions() as db:
            secondary = await db.scalars(
                select(Snapshot.catalog_ref).where(Snapshot.endpoint_ref == "secondary")
            )
            assert set(secondary) == {s.catalogRef for s in other}

        store = DbExecutionPlanStore(sessions)
        for plan in plans:
            loaded = await store.load(plan.planRef)
            assert loaded == plan
            exact = await repo.load(loaded.payload.harnessCatalogRef)
            assert exact.snapshot.catalogRef == plan.payload.harnessCatalogRef
        print("catalog plans resolved", len(plans))
