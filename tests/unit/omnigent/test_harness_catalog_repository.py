"""Durable harness-catalog observation semantics.

Regression coverage for MoonLadderStudios/MoonMind#3451: re-synchronizing
unchanged endpoint inventory must record a fresh immutable observation instead
of failing on a content-uniqueness constraint, and observation history must be
bounded without dropping authority snapshots pinned by trust records or Agent
Profile versions.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import delete, event, func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from api_service.db.models import (
    Base,
    OmnigentAgentProfile,
    OmnigentAgentProfileVersion,
    OmnigentCatalogPruneCursor,
    OmnigentExecutionPlanRecord,
    OmnigentHarnessCatalogSnapshotRecord,
    OmnigentHarnessTrustRecord,
)
from moonmind.omnigent.harness_platform.catalog_service import (
    DbHarnessCatalogRepository,
    InMemoryHarnessCatalogRepository,
    OmnigentHarnessCatalogService,
)

_BUILD_DIGEST = "sha256:" + "a" * 64


class _FakeInventoryClient:
    async def get_version(self) -> str:
        return "1.2.3"

    async def list_harnesses(self) -> list[dict]:
        return [
            {
                "id": "opencode-native",
                "label": "OpenCode",
                "capabilities": {"integration_mode": "native-server"},
            }
        ]

    async def list_agents(self) -> list[dict]:
        return [{"id": "opencode-native-ui", "version": "9"}]

    async def list_hosts(self) -> list[dict]:
        return []


class _Clock:
    def __init__(self) -> None:
        self._now = datetime(2026, 8, 23, tzinfo=UTC)

    def tick(self) -> datetime:
        self._now += timedelta(minutes=5)
        return self._now


async def _create_db(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/catalog.db")
    async with engine.begin() as conn:
        await conn.run_sync(
            Base.metadata.create_all,
            tables=[
                OmnigentHarnessCatalogSnapshotRecord.__table__,
                OmnigentCatalogPruneCursor.__table__,
                OmnigentHarnessTrustRecord.__table__,
                OmnigentAgentProfile.__table__,
                OmnigentAgentProfileVersion.__table__,
                OmnigentExecutionPlanRecord.__table__,
            ],
        )
    return engine, async_sessionmaker(engine, expire_on_commit=False)


@pytest.mark.asyncio
async def test_identical_inventory_resynchronizes_as_new_observation(
    tmp_path,
) -> None:
    """A second sync of unchanged content must not fail or dedupe away."""

    engine, factory = await _create_db(tmp_path)
    clock = _Clock()
    repository = DbHarnessCatalogRepository(factory)
    service = OmnigentHarnessCatalogService(
        client=_FakeInventoryClient(),
        repository=repository,
        endpoint_ref="default",
        omnigent_build_digest=_BUILD_DIGEST,
        clock=clock.tick,
    )

    first = await repository.persist(await service.synchronize())
    second = await repository.persist(await service.synchronize())

    assert first.snapshot.catalogRef != second.snapshot.catalogRef
    assert first.snapshot.sourceDigest == second.snapshot.sourceDigest
    latest = await repository.latest("default")
    assert latest is not None
    assert latest.snapshot.catalogRef == second.snapshot.catalogRef
    assert latest.snapshot.observedAt > first.snapshot.observedAt

    async with factory() as session:
        count = len(
            list(
                (
                    await session.execute(
                        select(OmnigentHarnessCatalogSnapshotRecord)
                    )
                ).scalars()
            )
        )
    assert count == 2
    await engine.dispose()


@pytest.mark.asyncio
async def test_observation_history_is_bounded_but_authority_survives(
    tmp_path,
) -> None:
    """Pruning keeps the newest window plus trust/profile-pinned snapshots."""

    engine, factory = await _create_db(tmp_path)
    clock = _Clock()
    repository = DbHarnessCatalogRepository(factory)
    service = OmnigentHarnessCatalogService(
        client=_FakeInventoryClient(),
        repository=repository,
        endpoint_ref="default",
        omnigent_build_digest=_BUILD_DIGEST,
        clock=clock.tick,
    )

    first = await service.synchronize()
    profiles = [(await service.synchronize()).snapshot.catalogRef for _ in range(3)]
    async with factory() as session:
        session.add(
            OmnigentAgentProfile(
                profile_id="profile-pin",
                display_name="Pin",
            )
        )
        for version, document in enumerate(
            [
                {"harness": {"catalogRef": profiles[0]}},
                {"catalogRef": profiles[1]},
                {"harnessCatalogRef": profiles[2]},
            ],
            start=1,
        ):
            session.add(
                OmnigentAgentProfileVersion(
                    profile_id="profile-pin",
                    version=version,
                    digest="sha256:" + str(version) * 64,
                    document=document,
                )
            )
        await session.commit()

    for _ in range(60):
        await repository.persist(await service.synchronize())

    async with factory() as session:
        total = await session.scalar(
            select(func.count()).select_from(OmnigentHarnessCatalogSnapshotRecord)
        )
        surviving_refs = set(
            (
                await session.execute(
                    select(OmnigentHarnessCatalogSnapshotRecord.catalog_ref)
                )
            ).scalars()
        )
        trust_refs = set(
            (
                await session.execute(select(OmnigentHarnessTrustRecord.catalog_ref))
            ).scalars()
        )

    # The trust record keeps its original catalog association, so the first
    # observation survives regardless of its age; everything else outside the
    # newest window is pruned.
    assert first.snapshot.catalogRef in surviving_refs
    assert trust_refs == {first.snapshot.catalogRef}
    assert set(profiles) <= surviving_refs
    assert total == 50 + len(profiles) + 1
    await engine.dispose()


@pytest.mark.asyncio
async def test_prune_pass_bounds_reads_and_revisits_released_pins(tmp_path) -> None:
    """A long run of pins must neither monopolize cleanup nor hide a released pin."""

    engine, factory = await _create_db(tmp_path)
    service = OmnigentHarnessCatalogService(
        client=_FakeInventoryClient(),
        repository=InMemoryHarnessCatalogRepository(),
        endpoint_ref="default",
        omnigent_build_digest=_BUILD_DIGEST,
        clock=_Clock().tick,
    )
    observations = [await service.synchronize() for _ in range(250)]
    refs = [o.snapshot.catalogRef for o in observations]
    async with factory.begin() as session:
        for index, result in enumerate(observations):
            await DbHarnessCatalogRepository.persist_in_session(session, result)
            if index == 1:
                continue
            session.add(
                OmnigentExecutionPlanRecord(
                    plan_ref=f"plan-{index}",
                    schema_version="omnigent.execution-plan.v1",
                    payload_json={"harnessCatalogRef": refs[index]},
                    harness_id="opencode-native",
                    harness_implementation_ref="implementation",
                    host_class_ref="host-class",
                    launch_policy_ref="launch-policy",
                    execution_realizer_ref="realizer",
                )
            )

    reads = []

    def record_reads(conn, cursor, statement, parameters, context, many):
        if "omnigent_execution_plans" in statement:
            reads.append(("pins", statement, parameters))
        elif statement.startswith("SELECT") and "catalog_snapshots" in statement:
            reads.append(("candidates", statement, parameters))

    event.listen(engine.sync_engine, "before_cursor_execute", record_reads)
    try:
        # Instantiate a fresh repository on every pass to exercise restart.
        for attempt in range(9):
            async with factory() as session:
                await DbHarnessCatalogRepository(factory)._prune_observations(
                    session, endpoint_ref="default"
                )
            if attempt == 0:
                assert sum(kind == "pins" for kind, *_ in reads) == 1
                async with factory.begin() as session:
                    await session.execute(
                        delete(OmnigentExecutionPlanRecord).where(
                            OmnigentExecutionPlanRecord.plan_ref == "plan-199"
                        )
                    )
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", record_reads)

    async with engine.connect() as conn:
        for kind, statement, parameters in reads:
            if kind == "candidates":
                rows = (await conn.exec_driver_sql(statement, parameters)).all()
                assert len(rows) <= 64
            else:
                plan = await conn.exec_driver_sql(
                    "EXPLAIN QUERY PLAN " + statement, parameters
                )
                assert not any(
                    "SCAN omnigent_execution_plans" in row[-1] for row in plan
                )
        surviving = set(
            await conn.scalars(select(OmnigentHarnessCatalogSnapshotRecord.catalog_ref))
        )
    assert surviving == set(refs) - {refs[1], refs[199]}
    await engine.dispose()


@pytest.mark.asyncio
async def test_failed_prune_does_not_invalidate_committed_freshness(tmp_path, caplog):
    engine, factory = await _create_db(tmp_path)
    repository = DbHarnessCatalogRepository(factory)
    service = OmnigentHarnessCatalogService(
        client=_FakeInventoryClient(),
        repository=repository,
        endpoint_ref="default",
        omnigent_build_digest=_BUILD_DIGEST,
        clock=_Clock().tick,
    )
    for _ in range(51):
        await service.synchronize()
    async with engine.begin() as conn:
        await conn.exec_driver_sql(
            "CREATE TRIGGER interrupt BEFORE DELETE ON omnigent_harness_catalog_snapshots "
            "BEGIN SELECT RAISE(ABORT, 'prune interrupted'); END"
        )

    result = await service.synchronize()
    assert "prune interrupted" in caplog.text
    assert (await repository.latest("default")).snapshot == result.snapshot
    async with engine.begin() as conn:
        await conn.exec_driver_sql("DROP TRIGGER interrupt")
    await service.synchronize()
    async with factory() as session:
        assert await session.scalar(
            select(func.count()).select_from(OmnigentHarnessCatalogSnapshotRecord)
        ) == 51
    await engine.dispose()
