"""Create readiness costs the same with years of Omnigent history.

MoonLadderStudios/MoonMind#5494. Workflow Create polls
``GET /api/omnigent/codex-catalog-readiness`` every two seconds while a
recoverable gate reason is shown, so its reads of the append-only Omnigent
ledgers must be bounded by live state or index seeks, never by total history.
SQLite's progress handler counts every virtual-machine instruction the
handler's statements execute, which measures rows read without depending on
how a particular plan is worded.
"""

from datetime import UTC, datetime, timedelta

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import event, insert
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from api_service.api.routers import omnigent_catalog as catalog
from api_service.db.models import (
    Base,
    OmnigentBridgeSession,
    OmnigentOAuthHostLeaseRecord,
    OmnigentObservation,
    OmnigentSession,
)
from tests.unit.api.routers.test_omnigent_catalog import _app

pytestmark = pytest.mark.asyncio

_LEDGER_TABLES = (
    "omnigent_oauth_host_leases",
    "omnigent_bridge_sessions",
    "omnigent_sessions",
    "omnigent_observations",
)
_NOW = datetime.now(UTC)
_YEAR_AGO = _NOW - timedelta(days=365)


@pytest_asyncio.fixture
async def database(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/readiness.db")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    try:
        yield engine
    finally:
        await engine.dispose()


def _lease(key: str, *, status: str, capabilities: dict, at: datetime) -> dict:
    return {
        "lease_id": key,
        "provider_profile_id": "codex-oauth",
        "provider_lease_id": f"provider-{key}",
        "binding_ref": "binding-codex-oauth",
        "credential_generation": 1,
        "holder_workflow_id": f"workflow-{key}",
        "idempotency_key": key,
        "lease_purpose": "execution_direct",
        "status": status,
        "acquired_at": at,
        "last_heartbeat_at": at,
        "expires_at": at + timedelta(hours=1),
        "host_capabilities_json": capabilities,
    }


def _bridge_session(key: str, *, metadata: dict, at: datetime) -> dict:
    return {
        "bridge_session_id": key,
        "provider": "codex",
        "compatibility_profile": "omnigent.server.v1",
        "moonmind_workflow_id": f"workflow-{key}",
        "moonmind_agent_run_id": f"agent-run-{key}",
        "idempotency_key": key,
        "omnigent_endpoint_ref": "default",
        "host_type": "on_demand_docker",
        "metadata_": metadata,
        "created_at": at,
        "updated_at": at,
    }


def _attested_metadata(validated_at: datetime) -> dict:
    server_sha = "1" * 64
    host_sha = "2" * 64
    return {
        catalog.EGRESS_CLEANUP_AUTHORITY_KEY: {
            "schemaVersion": catalog.EGRESS_CLEANUP_AUTHORITY_VERSION,
            "phase": "attested",
            "egressEvidence": {
                "serverImageRefObserved": "registry.test/server@sha256:" + server_sha,
                "serverImageDigest": "sha256:" + server_sha,
                "workloadImageRef": "registry.test/host@sha256:" + host_sha,
                "workloadImageDigest": "sha256:" + host_sha,
                "validatedAt": validated_at.isoformat(),
            },
        }
    }


def _session(key: str) -> dict:
    return {
        "session_id": key,
        "moonmind_workflow_id": f"workflow-{key}",
        "provider": "codex",
    }


def _observation(key: str, session_id: str, *, kind: str, at: datetime) -> dict:
    return {
        "observation_id": key,
        "session_id": session_id,
        "observation_type": kind,
        "source": "provider",
        "observed_at": at,
        "deduplication_key": key,
    }


async def _seed_live_state(session: AsyncSession) -> None:
    """One live host, one fresh deployment attestation, fresh observations."""

    recent = _NOW - timedelta(minutes=1)
    await session.execute(
        insert(OmnigentOAuthHostLeaseRecord),
        [
            _lease(
                "live",
                status="ready",
                capabilities={"harnesses": ["codex-native"]},
                at=recent,
            )
        ],
    )
    await session.execute(
        insert(OmnigentBridgeSession),
        [_bridge_session("live", metadata=_attested_metadata(recent), at=_NOW)],
    )
    await session.execute(insert(OmnigentSession), [_session("live")])
    await session.execute(
        insert(OmnigentObservation),
        [
            _observation("live-snapshot", "live", kind="provider_snapshot", at=recent),
            _observation("live-event", "live", kind="event_frontier", at=recent),
        ],
    )
    await session.commit()


async def _seed_history(session: AsyncSession, start: int, stop: int) -> None:
    """Finished hosts, old bridge sessions, and a year of observations."""

    kinds = (
        *catalog._SNAPSHOT_OBSERVATION_TYPES,
        *catalog._EVENT_OBSERVATION_TYPES,
        "status",
    )
    numbers = range(start, stop)
    await session.execute(
        insert(OmnigentOAuthHostLeaseRecord),
        [
            _lease(
                f"history-{number}",
                status=("stopped", "failed")[number % 2],
                capabilities={
                    "harnesses": ["retired-harness"],
                    "capabilities": ["retired-capability"],
                },
                at=_YEAR_AGO + timedelta(minutes=number),
            )
            for number in numbers
        ],
    )
    await session.execute(
        insert(OmnigentBridgeSession),
        [
            _bridge_session(
                f"history-{number}",
                metadata={"note": "finished"},
                at=_YEAR_AGO + timedelta(minutes=number),
            )
            for number in numbers
        ],
    )
    await session.execute(
        insert(OmnigentSession), [_session(f"history-{number}") for number in numbers]
    )
    await session.execute(
        insert(OmnigentObservation),
        [
            _observation(
                f"history-{number}-{offset}",
                f"history-{number}",
                kind=kinds[(number + offset) % len(kinds)],
                at=_YEAR_AGO + timedelta(minutes=number, seconds=offset),
            )
            for number in numbers
            for offset in range(4)
        ],
    )
    await session.commit()


async def _get_readiness(app, session: AsyncSession) -> tuple[dict, int, list[str]]:
    """Return the response, VM instructions executed, and statements issued."""

    statements: list[str] = []
    steps = 0

    def count() -> int:
        nonlocal steps
        steps += 1
        return 0

    def capture(_connection, _cursor, statement, *_args) -> None:
        statements.append(statement)

    connection = await session.connection()
    driver = (await connection.get_raw_connection()).driver_connection
    await driver.set_progress_handler(count, 1)
    event.listen(connection.sync_engine, "before_cursor_execute", capture)
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test"
        ) as client:
            response = await client.get("/api/omnigent/codex-catalog-readiness")
    finally:
        event.remove(connection.sync_engine, "before_cursor_execute", capture)
        await driver.set_progress_handler(None, 1)
    assert response.status_code == 200, response.text
    return response.json(), steps, statements


async def _ledger_query_plans(session: AsyncSession, statements: list[str]) -> list:
    """Query plans of the ledger reads, to explain a failed bound.

    Plans only explain: a scan of a live-state index and a scan of a whole
    ledger index print alike, so the bound itself is the instruction count.
    """

    connection = await session.connection()
    plans = []
    for statement in statements:
        if not any(table in statement for table in _LEDGER_TABLES):
            continue
        parameters = tuple(None for _ in range(statement.count("?")))
        plan = await connection.exec_driver_sql(
            "EXPLAIN QUERY PLAN " + statement, parameters
        )
        plans.append((statement, [row[-1] for row in plan.all()]))
    return plans


async def test_readiness_read_cost_does_not_grow_with_omnigent_history(
    database, monkeypatch
):
    async with AsyncSession(database, expire_on_commit=False) as session:
        app = _app(monkeypatch, session=session)
        await _seed_live_state(session)
        # More history than the newest-bridge-session window, so the bounded
        # manifest read is already at its cap.
        await _seed_history(session, 0, 300)
        await _get_readiness(app, session)  # warm SQLite's schema cache
        _, steps_with_history, _ = await _get_readiness(app, session)

        await _seed_history(session, 300, 3000)
        _, steps_with_ten_times_history, statements = await _get_readiness(app, session)

        assert steps_with_ten_times_history == steps_with_history, (
            steps_with_history,
            steps_with_ten_times_history,
            await _ledger_query_plans(session, statements),
        )


async def test_readiness_response_is_unchanged_by_omnigent_history(
    database, monkeypatch
):
    async with AsyncSession(database, expire_on_commit=False) as session:
        app = _app(monkeypatch, session=session)
        await _seed_live_state(session)
        live_only, _, _ = await _get_readiness(app, session)

        await _seed_history(session, 0, 300)
        with_history, _, _ = await _get_readiness(app, session)

    assert with_history == live_only
    # The live state is what the projection reports.
    diagnostics = live_only["compatibilityDiagnostics"]
    assert diagnostics["capabilitySummary"] == ["codex-native"]
    capabilities = {
        item["capability"]: item["state"]
        for item in live_only["admissionReadiness"]["capabilities"]
    }
    assert capabilities["provider_snapshot"] == "ready"
    assert capabilities["event_transport"] == "ready"
    assert capabilities["schema"] == "ready"
    assert capabilities["server_build"] == "ready"
