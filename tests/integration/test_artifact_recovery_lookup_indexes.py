"""Real PostgreSQL plans and reversible DDL for admission/journal lookups."""

import importlib
import json
import time
from datetime import UTC, datetime
from uuid import uuid4

import pytest
import pytest_asyncio
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import event, insert, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from api_service.db.models import OmnigentBridgeSessionEvent, TemporalArtifact
from api_service.services import single_user_conversion as conversion
from tests.artifact_access import access_for_test

pytestmark = [pytest.mark.integration, pytest.mark.integration_ci, pytest.mark.asyncio]

MIGRATION = importlib.import_module(
    "api_service.migrations.versions.401_artifact_recovery_lookup_indexes"
)
OWNER_MIGRATION = importlib.import_module(
    "api_service.migrations.versions.427_artifact_owner_marks"
)
RECOVERY_INDEX = "ix_temporal_artifacts_recovery_owner"
JOURNAL_INDEX = "ix_omnigent_bridge_session_events_artifact_ref"


@pytest_asyncio.fixture
async def lookup_database(control_plane_postgres_url):
    schema = f"recovery_lookup_{uuid4().hex}"
    engine = create_async_engine(
        control_plane_postgres_url,
        connect_args={
            "server_settings": {"search_path": schema, "statement_timeout": "15000"}
        },
    )
    async with engine.begin() as connection:
        await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        await connection.run_sync(TemporalArtifact.__table__.create)
        await connection.run_sync(OmnigentBridgeSessionEvent.__table__.create)
    try:
        yield engine
    finally:
        async with engine.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await engine.dispose()


async def migrate(connection, direction, migration=MIGRATION):
    def apply(sync_connection):
        with Operations.context(MigrationContext.configure(sync_connection)):
            getattr(migration, direction)()

    await connection.run_sync(apply)


async def recovery_statement(session, engine):
    captured = []

    def capture(_connection, _cursor, statement, parameters, *_args):
        if statement.startswith("SELECT temporal_artifacts.artifact_id"):
            captured.append((statement, parameters))

    event.listen(engine.sync_engine, "before_cursor_execute", capture)
    try:
        pending = await conversion._has_pending_artifact_recovery(session)
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", capture)
    return pending, captured.pop()


async def generic_plan(connection, statement, parameters):
    # Force the plan used after asyncpg/PostgreSQL start reusing a prepared
    # statement; a custom plan alone can conceal parameterized index constants.
    from psycopg2.extensions import adapt

    await connection.exec_driver_sql("SET LOCAL plan_cache_mode = force_generic_plan")
    await connection.exec_driver_sql("PREPARE recovery_lookup AS " + statement)
    try:
        arguments = ", ".join(adapt(value).getquoted().decode() for value in parameters)
        result = await connection.exec_driver_sql(
            "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) EXECUTE recovery_lookup("
            + arguments
            + ")"
        )
        return result.scalar_one()[0]
    finally:
        await connection.exec_driver_sql("DEALLOCATE recovery_lookup")
        await connection.exec_driver_sql("SET LOCAL plan_cache_mode = DEFAULT")


def plan_nodes(plan):
    yield plan
    for child in plan.get("Plans", []):
        yield from plan_nodes(child)


def assert_indexed(plan, name):
    nodes = list(plan_nodes(plan["Plan"]))
    assert any(node.get("Index Name") == name for node in nodes), nodes
    assert not any(node["Node Type"] == "Seq Scan" for node in nodes), nodes


@pytest.mark.parametrize("auth_provider", ["disabled", "oidc"])
async def test_negative_recovery_probe_uses_migrated_index_with_generic_plans(
    lookup_database, monkeypatch, auth_provider
):
    monkeypatch.setenv("AUTH_PROVIDER", auth_provider)
    monkeypatch.delenv("DEFAULT_USER_ID", raising=False)
    async with lookup_database.begin() as connection:
        await migrate(connection, "downgrade")
        await connection.execute(
            insert(TemporalArtifact),
            [
                {
                    "artifact_id": f"history-{number}",
                    "storage_key": f"history-{number}",
                    "created_by_principal": (
                        conversion.DEPLOYMENT_SUBJECT_ID if number % 2 else "operator"
                    ),
                    "operator_recovery_granted": auth_provider != "disabled"
                    and bool(number % 2),
                    "metadata_json": {"retained": "x" * 128},
                }
                for number in range(12000)
            ],
        )
        await connection.exec_driver_sql("ANALYZE temporal_artifacts")
    async with AsyncSession(lookup_database) as session:
        pending, (statement, parameters) = await recovery_statement(
            session, lookup_database
        )
        assert not pending
        connection = await session.connection()
        before = await generic_plan(connection, statement, parameters)
        await migrate(connection, "upgrade")
        await connection.exec_driver_sql("ANALYZE temporal_artifacts")
        after = await generic_plan(connection, statement, parameters)
        assert_indexed(after, RECOVERY_INDEX)
        assert after["Plan"]["Actual Rows"] == 0
        assert (
            after["Plan"]["Shared Hit Blocks"] + after["Plan"]["Shared Read Blocks"]
            < 32
        )
        print(
            json.dumps(
                {
                    "probe": "artifact_recovery",
                    "auth": auth_provider,
                    "rows": 12000,
                    "before_ms": before["Execution Time"],
                    "after_ms": after["Execution Time"],
                    "after_blocks": after["Plan"]["Shared Hit Blocks"]
                    + after["Plan"]["Shared Read Blocks"],
                }
            )
        )
        # Committed new work cannot hide behind cached process readiness.
        session.add(
            TemporalArtifact(
                artifact_id="late-owner",
                storage_key="late-owner",
                created_by_principal=str(uuid4()),
            )
        )
        await session.commit()
    async with AsyncSession(lookup_database) as restarted:
        assert await conversion._has_pending_artifact_recovery(restarted)
        await restarted.execute(
            update(TemporalArtifact)
            .where(TemporalArtifact.artifact_id == "late-owner")
            .values(operator_recovery_granted=True)
        )
        await restarted.commit()
        assert not await conversion._has_pending_artifact_recovery(restarted)


async def test_owners_saved_work_neither_blocks_nor_slows_admission(
    lookup_database, monkeypatch
):
    monkeypatch.setenv("AUTH_PROVIDER", "disabled")
    monkeypatch.delenv("DEFAULT_USER_ID", raising=False)
    person = str(uuid4())
    columns = [
        column
        for column in TemporalArtifact.__table__.c
        if column.name != "created_by_owner"
    ]
    async with lookup_database.begin() as connection:
        await migrate(connection, "downgrade", OWNER_MIGRATION)
        await connection.execute(
            text(
                "INSERT INTO temporal_artifacts "
                "(artifact_id, storage_key, created_by_principal, metadata) "
                "VALUES ('retained', 'retained', :person, '{}')"
            ),
            {"person": person},
        )
        before = (await connection.execute(select(*columns))).all()
        await migrate(connection, "upgrade", OWNER_MIGRATION)
        assert (await connection.execute(select(*columns))).all() == before
    async with AsyncSession(lookup_database) as session:
        # Upgrading never mistakes a retained person's work for a current owner's.
        assert await conversion._has_pending_artifact_recovery(session)
        await session.execute(
            update(TemporalArtifact).values(operator_recovery_granted=True)
        )
        await session.execute(
            insert(TemporalArtifact),
            [
                {
                    "artifact_id": f"owned-{number}",
                    "storage_key": f"owned-{number}",
                    "created_by_principal": person,
                    "created_by_owner": True,
                    "metadata_json": {"saved": "x" * 128},
                }
                for number in range(12000)
            ],
        )
        await session.commit()
        await session.execute(text("ANALYZE temporal_artifacts"))
        pending, (statement, parameters) = await recovery_statement(
            session, lookup_database
        )
        assert not pending
        plan = await generic_plan(await session.connection(), statement, parameters)
        assert_indexed(plan, RECOVERY_INDEX)
        assert (
            plan["Plan"]["Shared Hit Blocks"] + plan["Plan"]["Shared Read Blocks"] < 32
        )


async def test_journal_reference_lookup_uses_migrated_index(lookup_database):
    async with lookup_database.begin() as connection:
        await migrate(connection, "downgrade")
        await connection.execute(
            insert(OmnigentBridgeSessionEvent),
            [
                {
                    "event_id": f"event-{number}",
                    "bridge_session_id": "retained-session",
                    "sequence": number,
                    "deduplication_key": str(number),
                    "timestamp": datetime.now(UTC),
                    "direction": "host_to_moonmind",
                    "event_type": "message",
                    "artifact_ref": f"artifact:journal-{number}",
                }
                for number in range(12000)
            ],
        )
        await connection.exec_driver_sql("ANALYZE omnigent_bridge_session_events")
        query = "SELECT event_id FROM omnigent_bridge_session_events WHERE artifact_ref IN ('missing', 'artifact:missing', 'missing-alias') LIMIT 1"
        before = (
            await connection.exec_driver_sql(
                "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + query
            )
        ).scalar_one()[0]
        await migrate(connection, "upgrade")
        after = (
            await connection.exec_driver_sql(
                "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + query
            )
        ).scalar_one()[0]
        assert_indexed(after, JOURNAL_INDEX)
        print(
            json.dumps(
                {
                    "probe": "journal_reference",
                    "rows": 12000,
                    "before_ms": before["Execution Time"],
                    "after_ms": after["Execution Time"],
                }
            )
        )
        found = await connection.scalar(
            select(OmnigentBridgeSessionEvent.event_id)
            .where(
                OmnigentBridgeSessionEvent.artifact_ref.in_(
                    ("missing", "artifact:journal-11999")
                )
            )
            .limit(1)
        )
        assert found == "event-11999"


async def test_index_migration_roundtrip_preserves_grants_and_references(
    lookup_database,
):
    async with lookup_database.begin() as connection:
        await migrate(connection, "downgrade")
        await connection.execute(
            insert(TemporalArtifact),
            [
                {
                    "artifact_id": "retained",
                    "storage_key": "immutable-blob",
                    "created_by_principal": str(uuid4()),
                    "operator_recovery_granted": True,
                    "metadata_json": {"quarantine": True},
                },
                {
                    "artifact_id": "unconverted",
                    "storage_key": "unconverted",
                    "created_by_principal": str(uuid4()),
                    "operator_recovery_granted": False,
                    "metadata_json": {},
                },
            ],
        )
        await connection.execute(
            insert(OmnigentBridgeSessionEvent).values(
                event_id="retained-event",
                bridge_session_id="retained-session",
                sequence=1,
                deduplication_key="1",
                timestamp=datetime.now(UTC),
                direction="host_to_moonmind",
                event_type="message",
                artifact_ref="artifact:retained",
                metadata_={"evidence": True},
            )
        )
        before_artifacts = (
            await connection.execute(
                select(TemporalArtifact.__table__).order_by(
                    TemporalArtifact.artifact_id
                )
            )
        ).all()
        before_events = (
            await connection.execute(select(OmnigentBridgeSessionEvent.__table__))
        ).all()
        for direction in ("upgrade", "downgrade", "upgrade"):
            await migrate(connection, direction)
            assert (
                await connection.execute(
                    select(TemporalArtifact.__table__).order_by(
                        TemporalArtifact.artifact_id
                    )
                )
            ).all() == before_artifacts
            assert (
                await connection.execute(select(OmnigentBridgeSessionEvent.__table__))
            ).all() == before_events
            installed = set(
                (
                    await connection.execute(
                        text(
                            "SELECT indexname FROM pg_indexes WHERE schemaname = current_schema()"
                        )
                    )
                ).scalars()
            )
            assert (RECOVERY_INDEX in installed) is (direction == "upgrade")
            assert (JOURNAL_INDEX in installed) is (direction == "upgrade")


async def test_retained_history_startup_admission_and_retention(
    lookup_database, monkeypatch, tmp_path, record_property
):
    """Bounded real startup/request/schedule/sweep composition for #4991.

    Historical rows are retained tombstones. The admitted inputs are produced
    and read by the artifact service; only the Temporal schedule RPC is a double.
    No completion ledger or artifact availability result is fabricated.
    """
    from api_service.db import models
    from moonmind.config.settings import settings
    from tests.integration.reliability.test_schedule_input_retention_postgres import (
        adapter,
        expired_input,
        write_schedule,
    )
    from tests.unit.workflows.temporal.test_saved_work_retention_4017 import _service
    from tests.unit.workflows.temporal.test_schedule_input_retention import FUTURE

    monkeypatch.setenv("AUTH_PROVIDER", "disabled")
    monkeypatch.delenv("DEFAULT_USER_ID", raising=False)
    monkeypatch.setattr(settings.workflow, "default_runtime", "codex_cli")
    async with lookup_database.begin() as connection:
        await connection.run_sync(models.Base.metadata.create_all)
    async with AsyncSession(lookup_database, expire_on_commit=False) as session:
        completion = await conversion.run_guarded_upgrade(
            session, operator_authorized=True
        )
        assert completion.published

    size = 12000
    tombstoned = datetime(2020, 1, 1, tzinfo=UTC)
    async with lookup_database.begin() as connection:
        await connection.execute(
            insert(TemporalArtifact),
            [
                {
                    "artifact_id": f"history-{n}",
                    "storage_key": f"history-{n}",
                    "created_by_principal": "service:retained-producer",
                    "status": models.TemporalArtifactStatus.DELETED,
                    "deleted_at": tombstoned,
                    "hard_deleted_at": tombstoned,
                    "tombstoned_at": tombstoned,
                    "metadata_json": {"retained": "x" * 128},
                }
                for n in range(size)
            ],
        )
        await connection.exec_driver_sql("ANALYZE temporal_artifacts")

    captured = []

    def capture(_connection, _cursor, statement, parameters, *_args):
        if statement.startswith("SELECT "):
            captured.append((statement, parameters))

    event.listen(lookup_database.sync_engine, "before_cursor_execute", capture)
    try:
        started = time.monotonic()
        async with AsyncSession(lookup_database) as restarted:
            replay = await conversion.run_guarded_upgrade(
                restarted, operator_authorized=True
            )
            assert replay.published and replay.digest == completion.digest
            assert not restarted.in_transaction()
        startup_seconds = time.monotonic() - started
        startup_queries = len(captured)
        assert startup_queries <= 20, captured
        probe = next(
            item
            for item in captured
            if item[0].startswith("SELECT temporal_artifacts.artifact_id")
        )
        async with lookup_database.begin() as connection:
            startup_plan = await generic_plan(connection, *probe)
        assert_indexed(startup_plan, RECOVERY_INDEX)
        assert startup_plan["Plan"]["Actual Rows"] == 0
        assert (
            startup_plan["Plan"]["Shared Hit Blocks"]
            + startup_plan["Plan"]["Shared Read Blocks"]
            < 32
        )
        # The ordinary request admission guard reads the same certified state.
        async with AsyncSession(lookup_database) as request:
            assert (await conversion.startup_guard_decision(request)).eligible

        async with AsyncSession(lookup_database, expire_on_commit=False) as session:
            service = _service(session, tmp_path)
            saved, first, second = [await expired_input(service) for _ in range(3)]
            temporal = adapter()
            await write_schedule(session, saved.artifact_id, temporal, tmp_path)
            temporal.create_schedule.assert_awaited_once()
            ids = [row.artifact_id for row in (saved, first, second)]
            commit = service._repository.commit
            unlocked_checkpoints = []

            async def observe_commit():
                await commit()
                assert not session.in_transaction()
                # Independent connection can lock every input at each page
                # boundary. A transaction retained across candidates fails NOWAIT.
                async with AsyncSession(lookup_database) as observer:
                    rows = (
                        await observer.scalars(
                            select(TemporalArtifact)
                            .where(TemporalArtifact.artifact_id.in_(ids))
                            .with_for_update(nowait=True)
                        )
                    ).all()
                    unlocked_checkpoints.append(
                        sum(
                            row.status == models.TemporalArtifactStatus.DELETED
                            for row in rows
                        )
                    )

            monkeypatch.setattr(service._repository, "commit", observe_commit)
            captured.clear()
            started = time.monotonic()
            for _ in range(2):
                result = await service.sweep_lifecycle(
                    principal="service:sweeper", now=FUTURE, limit=1
                )
                assert result.soft_deleted_count == 1
            again = await service.sweep_lifecycle(
                principal="service:sweeper", now=FUTURE, limit=1
            )
            assert again.soft_deleted_count == 0
            assert (
                await service.read(
                    artifact_id=saved.artifact_id, access=access_for_test("operator")
                )
            )[1] == b'{"instructions":"retained"}'
            sweep_seconds = time.monotonic() - started
            assert 1 in unlocked_checkpoints and 2 in unlocked_checkpoints
            expiry_query = next(
                item
                for item in captured
                if "ORDER BY temporal_artifacts.expires_at" in item[0]
            )
            # End the read transaction before plan observation on another connection.
            await session.rollback()
        async with lookup_database.begin() as connection:
            expiry_plan = (
                await connection.exec_driver_sql(
                    "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + expiry_query[0],
                    expiry_query[1],
                )
            ).scalar_one()[0]
        assert any(
            node.get("Index Name") == "ix_temporal_artifacts_expires_at"
            for node in plan_nodes(expiry_plan["Plan"])
        )
        assert (
            expiry_plan["Plan"]["Shared Hit Blocks"]
            + expiry_plan["Plan"]["Shared Read Blocks"]
            < 256
        )
        evidence = {
            "fixture_rows": size,
            "history_kind": "artifact_tombstones",
            "produced_inputs": 3,
            "page_limit": 1,
            "startup_queries": startup_queries,
            "startup_seconds": startup_seconds,
            "sweep_seconds": sweep_seconds,
            "unlocked_checkpoints": unlocked_checkpoints,
            "startup_plan": startup_plan,
            "expiry_plan": expiry_plan,
        }
        record_property("retained_scale", json.dumps(evidence))
        print(json.dumps(evidence))
    finally:
        event.remove(lookup_database.sync_engine, "before_cursor_execute", capture)


async def _seed_lifecycle_history(connection, size, candidates):
    from api_service.db import models

    await connection.run_sync(models.Base.metadata.create_all)
    await connection.exec_driver_sql(
        """
        INSERT INTO temporal_artifacts
            (artifact_id, storage_key, status, deleted_at, hard_deleted_at,
             tombstoned_at, content_type, metadata)
        SELECT 'history-' || n, 'key-' || n,
               (CASE WHEN n % 2 = 0 THEN 'deleted' ELSE 'complete' END)::temporalartifactstatus,
               stamp, stamp, stamp, 'application/json',
               jsonb_build_object('artifact_kind', 'output', 'padding', repeat('x', 128))
        FROM generate_series(1, $1::integer) n,
             LATERAL (SELECT CASE WHEN n % 2 = 0 THEN now() - interval '1 day' END AS stamp) s
        """,
        (size,),
    )
    await connection.exec_driver_sql(
        """
        INSERT INTO temporal_artifact_links
            (id, artifact_id, namespace, workflow_id, run_id, link_type)
        SELECT gen_random_uuid(), artifact_id, 'default', artifact_id, 'run', 'output.checkpoint'
        FROM temporal_artifacts
        """
    )
    for n in range(candidates):
        await connection.exec_driver_sql(
            """
            INSERT INTO temporal_artifacts
                (artifact_id, storage_key, status, deleted_at, metadata)
            VALUES ($1, $1, 'complete', NULL, '{"artifact_kind":"checkpoint_manifest"}'),
                   ($2, $2, 'deleted', now() - interval '1 day', '{}')
            """,
            (f"root-{n}", f"pending-{n}"),
        )
    for table in ("temporal_artifacts", "temporal_artifact_links"):
        await connection.exec_driver_sql(f"ANALYZE {table}")


async def _selection_plans(engine):
    from datetime import timedelta

    from moonmind.workflows.temporal.artifacts import TemporalArtifactRepository

    captured = []

    def capture(_connection, _cursor, statement, parameters, *_args):
        if statement.startswith("SELECT "):
            captured.append((statement, parameters))

    async with AsyncSession(engine) as session:
        repo = TemporalArtifactRepository(session)
        now = datetime.now(UTC)
        event.listen(engine.sync_engine, "before_cursor_execute", capture)
        try:
            roots = await repo.list_unsealed_retained_roots(now=now, limit=1)
            deletes = await repo.list_deleted_for_hard_delete(
                cutoff=now - timedelta(hours=1), limit=500
            )
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", capture)
        return captured, (len(roots), len(deletes))


async def _explain(connection, sql, parameters=()):
    result = await connection.exec_driver_sql(
        "EXPLAIN (ANALYZE, BUFFERS, TIMING OFF, FORMAT JSON) " + sql, parameters
    )
    return result.scalar_one()[0]


@pytest.mark.parametrize("size", [4000, 40000])
@pytest.mark.parametrize("candidates", [0, 3])
async def test_lifecycle_selection_bounds(
    lookup_database, size, candidates, record_property
):
    migration = importlib.import_module(
        "api_service.migrations.versions.422_artifact_lifecycle_indexes"
    )
    async with lookup_database.begin() as connection:
        await _seed_lifecycle_history(connection, size, candidates)
        if size == 40000:
            await migrate(connection, "downgrade", migration)
            await migrate(connection, "upgrade", migration)
    statements, counts = await _selection_plans(lookup_database)
    assert counts == (min(1, candidates), candidates)
    async with lookup_database.begin() as connection:
        for name, statement in zip(("roots", "deletes"), statements, strict=True):
            for explain in (_explain, generic_plan):
                plan = await explain(connection, *statement)
                record_property(name + explain.__name__, json.dumps(plan))
                node = plan["Plan"]
                assert node["Shared Hit Blocks"] + node["Shared Read Blocks"] < 128
                for scan in plan_nodes(node):
                    assert scan["Actual Rows"] * scan["Actual Loops"] < 100
                    assert scan.get("Rows Removed by Filter", 0) < 100


async def test_pending_delete_pages_skip_active_references(
    lookup_database, tmp_path, record_property
):
    """Earlier protected rows must not consume the pending-delete page limit."""
    from datetime import timedelta

    from api_service.db import models
    from moonmind.omnigent.bridge_store import SEALED_JOURNAL_CHUNKS_KEY
    from moonmind.workflows.temporal.artifacts import (
        LocalTemporalArtifactStore,
        TemporalArtifactRepository,
        TemporalArtifactService,
        generate_artifact_id,
    )

    async with lookup_database.begin() as connection:
        await _seed_lifecycle_history(connection, 4000, 0)
    now = datetime.now(UTC)
    store = LocalTemporalArtifactStore(tmp_path / "objects")
    ids = [generate_artifact_id(now) for _ in range(7)]
    async with AsyncSession(lookup_database) as session:
        for i, ref in enumerate(ids):
            store.write_bytes(ref, b"retained bytes", content_type="text/plain")
            session.add(
                TemporalArtifact(
                    artifact_id=ref,
                    storage_backend=store.backend,
                    storage_key=ref,
                    status=models.TemporalArtifactStatus.DELETED,
                    deleted_at=now - timedelta(days=1) + timedelta(seconds=i),
                )
            )
        await session.flush()
        session.add(
            models.OmnigentBridgeSession(
                bridge_session_id="live",
                provider="codex",
                compatibility_profile="default",
                moonmind_workflow_id="workflow",
                moonmind_agent_run_id="agent-run",
                idempotency_key="journal",
                omnigent_endpoint_ref="endpoint",
                host_type="proxy",
                status="active",
                metadata_={
                    SEALED_JOURNAL_CHUNKS_KEY: [{"raw": ids[0], "normalized": ids[1]}]
                },
            )
        )
        session.add(
            models.TemporalExecutionCanonicalRecord(
                namespace="default",
                workflow_id="workflow",
                run_id="run",
                workflow_type=models.TemporalWorkflowType.USER_WORKFLOW,
                state=models.MoonMindWorkflowState.EXECUTING,
                entry="run",
            )
        )
        session.add(
            models.TemporalArtifactLink(
                artifact_id=ids[2],
                namespace="default",
                workflow_id="workflow",
                run_id="run",
                link_type="input.context",
            )
        )
        await session.commit()

    queries = []
    pages = []

    def observe(_connection, _cursor, statement, parameters, *_args):
        if "owner_order" in statement:
            queries.append(len(pages) + 1)

    event.listen(lookup_database.sync_engine, "before_cursor_execute", observe)
    try:
        async with AsyncSession(lookup_database, expire_on_commit=False) as session:
            repo = TemporalArtifactRepository(session)
            service = TemporalArtifactService(
                repo, store=store, lifecycle_hard_delete_after_seconds=3600
            )
            summary = await service.drain_lifecycle(
                principal="service:lifecycle",
                limit=1,
                now=now,
                time_budget=timedelta(minutes=1),
                on_page=lambda page: pages.append(page.hard_deleted_count),
            )
            assert not await repo.list_pending_deletion_intents(limit=1)
    finally:
        event.remove(lookup_database.sync_engine, "before_cursor_execute", observe)
    record_property("root_query_pages", json.dumps(queries))
    record_property("hard_deletes_by_page", json.dumps(pages))
    assert summary.drained and pages == [1, 1, 1, 1, 0]
    assert queries == [1]
    assert [ref for ref in ids if store.object_exists(ref)] == ids[:3]
