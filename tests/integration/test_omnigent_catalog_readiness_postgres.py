"""Create readiness reads a bounded number of stored rows on PostgreSQL.

MoonLadderStudios/MoonMind#5494 and #5743. Deployments run PostgreSQL, whose
planner can choose differently from SQLite's. ``EXPLAIN ANALYZE`` of each
statement a readiness handler issues against a growing table counts the rows
every scan actually read, including rows a filter discarded, against tens of
thousands of historical rows.
"""

import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import event, insert, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from api_service.db.models import (
    Base,
    ManagedAgentProviderProfile,
    OmnigentHarnessCatalogSnapshotRecord,
    OmnigentOAuthHostBindingRecord,
    ProviderCredentialSource,
    RuntimeMaterializationMode,
)
from tests.unit.api.routers.test_omnigent_catalog import _app
from tests.unit.api.routers.test_omnigent_catalog_history_bounds import (
    _LEDGER_TABLES,
    _seed_history,
    _seed_live_state,
)
from tests.unit.api.routers.test_omnigent_execution_readiness import (
    document_for,
    offers,
    open_deployment,
    snapshot_of,
)
from tests.unit.services.test_omnigent_execution_plan_service import (
    _compiler_dependency_owner,  # noqa: F401 - autouse fixture for admission
)

pytestmark = [pytest.mark.integration, pytest.mark.integration_ci, pytest.mark.asyncio]

# The newest-bridge-session window is the largest read the handler may make.
_MAX_ROWS_PER_SCAN = 100


@pytest_asyncio.fixture
async def readiness_database(control_plane_postgres_url):
    schema = f"catalog_readiness_{uuid4().hex}"
    engine = create_async_engine(
        control_plane_postgres_url,
        connect_args={
            "server_settings": {"search_path": schema, "statement_timeout": "60000"}
        },
    )
    async with engine.begin() as connection:
        await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        await connection.run_sync(Base.metadata.create_all)
    try:
        yield engine
    finally:
        async with engine.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await engine.dispose()


def _scan_nodes(plan, tables=_LEDGER_TABLES):
    if plan.get("Relation Name") in tables:
        yield plan
    for child in plan.get("Plans", []):
        yield from _scan_nodes(child, tables)


def _rows_read(node) -> float:
    return node.get("Actual Loops", 1) * (
        node.get("Actual Rows", 0)
        + node.get("Rows Removed by Filter", 0)
        + node.get("Rows Removed by Index Recheck", 0)
    )


async def _explain(connection, statement, parameters) -> dict:
    plan = (
        await connection.exec_driver_sql(
            "EXPLAIN (ANALYZE, FORMAT JSON) " + statement, parameters
        )
    ).scalar_one()
    plan = json.loads(plan) if isinstance(plan, str) else plan
    return plan[0]["Plan"]


async def test_readiness_reads_a_bounded_number_of_ledger_rows(
    readiness_database, monkeypatch
):
    async with AsyncSession(readiness_database, expire_on_commit=False) as session:
        session.add(
            ManagedAgentProviderProfile(
                profile_id="codex-oauth",
                runtime_id="codex_cli",
                provider_id="openai",
                credential_source=ProviderCredentialSource.OAUTH_VOLUME,
                runtime_materialization_mode=RuntimeMaterializationMode.OAUTH_HOME,
                volume_ref="codex_auth_volume",
                volume_mount_path="/home/app/.codex",
                credential_generation=1,
                enabled=True,
            )
        )
        await session.flush()
        await session.execute(
            insert(OmnigentOAuthHostBindingRecord),
            [
                {
                    "binding_ref": "binding-codex-oauth",
                    "provider_profile_id": "codex-oauth",
                    "endpoint_ref": "default",
                    "harness": "codex-native",
                    "credential_mount_template_json": {},
                }
            ],
        )
        await _seed_live_state(session)
        await _seed_history(session, 0, 20_000)
        for table in _LEDGER_TABLES:
            await session.execute(text(f"ANALYZE {table}"))

        statements = []

        def capture(_connection, _cursor, statement, parameters, *_args):
            if any(table in statement for table in _LEDGER_TABLES):
                statements.append((statement, parameters))

        app = _app(monkeypatch, session=session)
        event.listen(readiness_database.sync_engine, "before_cursor_execute", capture)
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                response = await client.get("/api/omnigent/codex-catalog-readiness")
        finally:
            event.remove(
                readiness_database.sync_engine, "before_cursor_execute", capture
            )
        assert response.status_code == 200, response.text

        connection = await session.connection()
        scanned_tables = set()
        for statement, parameters in statements:
            for node in _scan_nodes(await _explain(connection, statement, parameters)):
                scanned_tables.add(node["Relation Name"])
                assert node["Node Type"] != "Seq Scan", (statement, node)
                assert _rows_read(node) <= _MAX_ROWS_PER_SCAN, (statement, node)
        assert scanned_tables == set(_LEDGER_TABLES)
        assert response.json()["compatibilityDiagnostics"]["capabilitySummary"] == [
            "codex-native"
        ]


async def test_generic_readiness_seeks_each_catalog_past_retained_history(
    readiness_database, monkeypatch
):
    """Distinct catalogs share statements, and old observations cost nothing."""

    table = OmnigentHarnessCatalogSnapshotRecord.__tablename__
    deployment = await open_deployment(readiness_database, monkeypatch)
    first = snapshot_of()
    await deployment.store_catalog(first)
    await deployment.add_profile("p0", document_for(first))
    targets, statements_for_one, _ = await deployment.counted_poll()
    assert offers(targets["p0"])
    assert await deployment.refusal("p0") is None

    for number in range(1, 10):
        snapshot = snapshot_of(
            source=number, endpoint="default" if number % 2 else f"e{number}"
        )
        await deployment.store_catalog(snapshot)
        await deployment.add_profile(f"p{number}", document_for(snapshot))
    old = datetime.now(UTC) - timedelta(days=30)
    async with readiness_database.begin() as connection:
        await connection.execute(
            insert(OmnigentHarnessCatalogSnapshotRecord),
            [
                {
                    "catalog_ref": f"omnigent-harness-catalog:sha256:{number:064x}",
                    "endpoint_ref": "default",
                    "omnigent_version": "0.11.0",
                    "omnigent_build_digest": "sha256:" + "4" * 64,
                    "observed_at": old - timedelta(minutes=number),
                    "source_digest": "sha256:" + "5" * 64,
                    "snapshot_json": {},
                }
                for number in range(20_000)
            ],
        )
        await connection.execute(text(f"ANALYZE {table}"))

    captured = []

    def capture(_connection, _cursor, statement, parameters, *_args):
        if table in statement:
            captured.append((statement, parameters))

    event.listen(readiness_database.sync_engine, "before_cursor_execute", capture)
    try:
        targets, statements, checkouts = await deployment.counted_poll()
    finally:
        event.remove(readiness_database.sync_engine, "before_cursor_execute", capture)

    assert len(targets) == 10
    assert all(offers(target) for target in targets.values())
    assert statements == statements_for_one
    assert checkouts == 1
    assert captured
    async with readiness_database.connect() as connection:
        for statement, parameters in captured:
            for node in _scan_nodes(
                await _explain(connection, statement, parameters), {table}
            ):
                assert _rows_read(node) <= len(targets), (statement, node)
