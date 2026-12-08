"""Create readiness reads a bounded number of ledger rows on PostgreSQL.

MoonLadderStudios/MoonMind#5494. Deployments run PostgreSQL, whose planner
can choose differently from SQLite's. ``EXPLAIN ANALYZE`` of each ledger
statement the readiness handler issues counts the rows every scan actually
read, including rows a filter discarded, against tens of thousands of
historical rows.
"""

import json
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import event, insert, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from api_service.db.models import (
    Base,
    ManagedAgentProviderProfile,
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


def _scan_nodes(plan):
    if plan.get("Relation Name") in _LEDGER_TABLES:
        yield plan
    for child in plan.get("Plans", []):
        yield from _scan_nodes(child)


def _rows_read(node) -> float:
    return node.get("Actual Loops", 1) * (
        node.get("Actual Rows", 0)
        + node.get("Rows Removed by Filter", 0)
        + node.get("Rows Removed by Index Recheck", 0)
    )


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
            plan = (
                await connection.exec_driver_sql(
                    "EXPLAIN (ANALYZE, FORMAT JSON) " + statement, parameters
                )
            ).scalar_one()
            plan = json.loads(plan) if isinstance(plan, str) else plan
            for node in _scan_nodes(plan[0]["Plan"]):
                scanned_tables.add(node["Relation Name"])
                assert node["Node Type"] != "Seq Scan", (statement, node)
                assert _rows_read(node) <= _MAX_ROWS_PER_SCAN, (statement, node)
        assert scanned_tables == set(_LEDGER_TABLES)
        assert response.json()["compatibilityDiagnostics"]["capabilitySummary"] == [
            "codex-native"
        ]
