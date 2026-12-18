"""Open admitted streams and waiting handlers leave the database pool available.

Drives the real operator admission, live-log and bridge stream routes and the
real execution service against a pooled PostgreSQL engine that is smaller than
the number of requests held open (MoonLadderStudios/MoonMind#5495). Quiet
bridge viewers poll the real journal store there too
(MoonLadderStudios/MoonMind#5754).
"""

import asyncio
import time
from collections import Counter
from collections.abc import Iterable
from types import SimpleNamespace

import pytest
import pytest_asyncio
from fastapi import Depends, FastAPI
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from api_service.api.routers import agent_runs, omnigent_bridge
from api_service.auth_providers import get_instance_access, instance_operator_principal
from api_service.db.base import get_async_session
from api_service.db.models import (
    MoonMindWorkflowState,
    OmnigentBridgeSession,
    TemporalExecutionCanonicalRecord,
    TemporalExecutionOwnerType,
    TemporalWorkflowType,
)
from api_service.services import single_user_conversion as conversion
from api_service.temporal_client import get_temporal_client_adapter
from moonmind.omnigent.bridge_config import HOST_PROTOCOL_MODE_PROXY
from moonmind.omnigent.bridge_store import OmnigentBridgeSessionStore
from tests.helpers.account_source import create_source_schema

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.integration_ci]

POOL_SIZE = 2
# Well under the 30 s pool timeout an exhausted pool makes a request wait.
PROMPT_SECONDS = 5.0
MOUNT = omnigent_bridge.OMNIGENT_BRIDGE_MOUNT_PATH
RUN_ID = "run-pool-5495"
PROJECTION_WORKFLOW_ID = "mm:pool-projection"
UPSTREAM_WORKFLOW_ID = "mm:pool-upstream"


class _IdleBridgeStore:
    """A bridge journal with no events yet; it never touches the database."""

    async def get_bridge_session_owner(self, bridge_session_id):
        return SimpleNamespace(workflow_id=PROJECTION_WORKFLOW_ID, agent_run_id=None)

    async def list_event_page(self, bridge_session_id, *, after, limit):
        return SimpleNamespace(
            rows=[], earliest_sequence=None, latest_sequence=after, has_more=False
        )

    async def get_bridge_session(self, bridge_session_id):
        return SimpleNamespace(status="running")

    async def get_session_by_provider_session_id(self, session_id):
        return None


class _IdleUpstreamProxy:
    """An upstream Omnigent session that is open but has nothing to send."""

    async def get_session_owner(self, session_id):
        return SimpleNamespace(workflow_id=UPSTREAM_WORKFLOW_ID, agent_run_id=None)

    async def stream_events(self, session_id, *, after):
        await asyncio.Event().wait()
        yield {}


class _UnreachableTemporal:
    async def describe_workflow(self, workflow_id):
        raise ConnectionError("Temporal is not part of this test")


class _Exchange:
    """One HTTP request held open against the ASGI app until the test ends it."""

    def __init__(self, app: FastAPI, path: str) -> None:
        self.path = path
        self.status: int | None = None
        self.started = asyncio.Event()
        self._disconnected = asyncio.Event()
        self._requested = False
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode(),
            "root_path": "",
            "query_string": b"",
            "headers": [(b"host", b"localhost:7000")],
            "client": ("127.0.0.1", 32000),
            "server": ("localhost", 7000),
        }
        self.task = asyncio.create_task(app(scope, self._receive, self._send))

    async def _receive(self):
        if not self._requested:
            self._requested = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await self._disconnected.wait()
        return {"type": "http.disconnect"}

    async def _send(self, message) -> None:
        if message["type"] == "http.response.start":
            self.status = message["status"]
            self.started.set()

    def disconnect(self) -> None:
        self._disconnected.set()


async def _wait_started(engine, exchanges: Iterable[_Exchange]) -> None:
    for exchange in exchanges:
        try:
            async with asyncio.timeout(PROMPT_SECONDS):
                await exchange.started.wait()
        except TimeoutError:
            pytest.fail(
                f"{exchange.path} was not admitted within {PROMPT_SECONDS}s; "
                f"pool: {engine.pool.status()}"
            )
        assert exchange.status == 200, exchange.path


async def _close(exchanges: Iterable[_Exchange]) -> None:
    exchanges = list(exchanges)
    for exchange in exchanges:
        exchange.disconnect()
    done, pending = await asyncio.wait(
        [exchange.task for exchange in exchanges], timeout=10
    )
    for task in pending:
        task.cancel()
    await asyncio.gather(*done, *pending, return_exceptions=True)


@pytest_asyncio.fixture
async def pooled(control_plane_postgres_url, monkeypatch, tmp_path):
    for name in (
        "DEFAULT_USER_ID",
        "MOONMIND_API_PUBLISH_HOST",
        "MOONMIND_TRUSTED_INGRESS",
        "MOONMIND_TRUSTED_PROXIES",
        "MOONMIND_PROXY_IDENTITY_HEADER",
        "MOONMIND_DEPLOYMENT_PROJECT_NAME",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AUTH_PROVIDER", "disabled")
    monkeypatch.setenv("MOONMIND_PUBLIC_BASE_URL", "")
    monkeypatch.setenv("MOONMIND_AGENT_RUNTIME_STORE", str(tmp_path / "agent_jobs"))

    engine = create_async_engine(
        control_plane_postgres_url,
        pool_pre_ping=True,
        pool_size=POOL_SIZE,
        max_overflow=0,
    )
    sessions = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with engine.begin() as connection:
        await connection.run_sync(create_source_schema)
    async with sessions() as session:
        published = await conversion.run_guarded_upgrade(
            session, operator_authorized=True
        )
        assert published.published, published.to_sanitized_dict()
        for workflow_id in (PROJECTION_WORKFLOW_ID, UPSTREAM_WORKFLOW_ID):
            session.add(
                TemporalExecutionCanonicalRecord(
                    workflow_id=workflow_id,
                    run_id="run-1",
                    workflow_type=TemporalWorkflowType.USER_WORKFLOW,
                    owner_id=instance_operator_principal(),
                    owner_type=TemporalExecutionOwnerType.USER,
                    state=MoonMindWorkflowState.EXECUTING,
                    entry="temporal",
                )
            )
        await session.commit()

    # Count every completion probe; there is no readiness cache to skip one.
    probes = []
    real_probe = conversion.completed_guarded_upgrade

    async def counted_probe(session):
        probes.append(session)
        return await real_probe(session)

    monkeypatch.setattr(conversion, "completed_guarded_upgrade", counted_probe)

    # A live-log stream tails an empty spool, so it stays open and idle.
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "live_streams.spool").write_bytes(b"")
    record = SimpleNamespace(
        status="running",
        live_stream_capable=True,
        workspace_path=str(workspace),
        workflow_id=PROJECTION_WORKFLOW_ID,
    )
    monkeypatch.setattr(agent_runs.ManagedRunStore, "load", lambda self, run_id: record)

    waiting = asyncio.Event()
    release = asyncio.Event()
    app = FastAPI()
    app.include_router(agent_runs.router, prefix="/api")
    app.include_router(omnigent_bridge.router, prefix=MOUNT)

    @app.get("/waits-on-temporal")
    async def waits_on_temporal(_admission=Depends(get_instance_access)):
        waiting.set()
        await release.wait()
        return {"waited": True}

    @app.get("/ordinary")
    async def ordinary(
        _admission=Depends(get_instance_access),
        session: AsyncSession = Depends(get_async_session),
    ):
        return {"value": (await session.execute(text("SELECT 1"))).scalar_one()}

    async def request_session():
        async with sessions() as session:
            yield session

    store = _IdleBridgeStore()
    proxy = _IdleUpstreamProxy()
    app.dependency_overrides[get_async_session] = request_session
    app.dependency_overrides[get_temporal_client_adapter] = _UnreachableTemporal
    app.dependency_overrides[omnigent_bridge._require_bridge_enabled] = (
        lambda: SimpleNamespace(host_protocol_mode=HOST_PROTOCOL_MODE_PROXY)
    )
    app.dependency_overrides[omnigent_bridge._get_bridge_store] = lambda: store
    app.dependency_overrides[omnigent_bridge._get_bridge_proxy] = lambda: proxy
    try:
        yield SimpleNamespace(
            app=app,
            engine=engine,
            sessions=sessions,
            probes=probes,
            waiting=waiting,
            release=release,
        )
    finally:
        release.set()
        await engine.dispose()


async def test_more_open_streams_than_the_pool_leave_ordinary_requests_prompt(pooled):
    streams = [
        _Exchange(pooled.app, f"/api/agent-runs/{RUN_ID}/logs/stream"),
        _Exchange(pooled.app, f"/api/agent-runs/{RUN_ID}/logs/stream"),
        _Exchange(pooled.app, f"{MOUNT}/bridge-sessions/brs-pool/stream"),
        _Exchange(pooled.app, f"{MOUNT}/v1/sessions/sess-pool/stream"),
    ]
    handler = _Exchange(pooled.app, "/waits-on-temporal")
    held = [*streams, handler]
    assert len(held) > POOL_SIZE
    try:
        await _wait_started(pooled.engine, streams)
        async with asyncio.timeout(PROMPT_SECONDS):
            await pooled.waiting.wait()

        ordinary = _Exchange(pooled.app, "/ordinary")
        try:
            async with asyncio.timeout(PROMPT_SECONDS):
                await ordinary.task
        except TimeoutError:
            ordinary.task.cancel()
            pytest.fail(
                f"an ordinary request waited over {PROMPT_SECONDS}s for the pool: "
                f"{pooled.engine.pool.status()}"
            )
        assert ordinary.status == 200
        # Every admitted request ran its own completion probe.
        assert len(pooled.probes) == len(held) + 1
        assert pooled.engine.pool.checkedout() == 0, pooled.engine.pool.status()
    finally:
        pooled.release.set()
        await _close(held)


async def test_an_idle_stream_holds_no_pooled_connection(pooled):
    stream = _Exchange(pooled.app, f"/api/agent-runs/{RUN_ID}/logs/stream")
    try:
        await _wait_started(pooled.engine, [stream])
        # Let the stream poll its empty spool a few times while idle.
        await asyncio.sleep(0.3)
        assert not stream.task.done()
        assert len(pooled.probes) == 1
        assert pooled.engine.pool.checkedout() == 0, pooled.engine.pool.status()
    finally:
        await _close([stream])


class _ConnectionUse:
    """Which task holds a pooled connection, and the statements each task ran."""

    def __init__(self, engine) -> None:
        self.holders: dict[int, asyncio.Task | None] = {}
        self.checkouts: Counter = Counter()
        self.statements: Counter = Counter()
        sync_engine = engine.sync_engine
        event.listen(sync_engine, "checkout", self._checkout)
        event.listen(sync_engine, "checkin", self._checkin)
        event.listen(sync_engine, "before_cursor_execute", self._statement)

    def _checkout(self, dbapi_connection, record, proxy) -> None:
        self.holders[id(record)] = asyncio.current_task()
        self.checkouts[asyncio.current_task()] += 1

    def _checkin(self, dbapi_connection, record) -> None:
        self.holders.pop(id(record), None)

    def _statement(self, conn, cursor, statement, parameters, context, many):
        self.statements[asyncio.current_task()] += 1

    def holds(self, task) -> bool:
        return task in self.holders.values()


class _BridgeViewer(_Exchange):
    """A bridge stream client recording each chunk it is sent.

    With each chunk it records whether the task sending it held a pooled
    connection, the statements that task had run, and when it arrived.
    """

    def __init__(self, app, path, use: _ConnectionUse) -> None:
        self.use = use
        self.chunks: list[tuple[str, bool, int, float]] = []
        self.senders: set[asyncio.Task | None] = set()
        super().__init__(app, path)

    async def _send(self, message) -> None:
        await super()._send(message)
        if message["type"] == "http.response.body" and message.get("body"):
            task = asyncio.current_task()
            self.senders.add(task)
            self.chunks.append(
                (
                    message["body"].decode(),
                    self.use.holds(task),
                    self.use.statements[task],
                    time.monotonic(),
                )
            )

    def count(self, marker: str) -> int:
        return sum(marker in chunk for chunk, *_ in self.chunks)


async def test_quiet_bridge_viewers_hold_no_connection_between_polls(
    pooled, monkeypatch
):
    bridge_session_id = "brs-pool-journal"
    async with pooled.sessions() as session:
        session.add(
            OmnigentBridgeSession(
                bridge_session_id=bridge_session_id,
                provider="omnigent",
                compatibility_profile="omnigent.server.v1",
                moonmind_workflow_id=PROJECTION_WORKFLOW_ID,
                moonmind_agent_run_id="run-pool-journal",
                idempotency_key="idem-pool-journal",
                omnigent_endpoint_ref="endpoint",
                omnigent_session_id="sess-pool-journal",
                host_type="managed",
                status="running",
                terminal_refs={},
                metadata_={},
            )
        )
        await session.commit()
    store = OmnigentBridgeSessionStore(pooled.sessions)
    pooled.app.dependency_overrides[omnigent_bridge._get_bridge_store] = lambda: store
    monkeypatch.setattr(omnigent_bridge, "_BRIDGE_STREAM_POLL_SECONDS", 0.02)
    use = _ConnectionUse(pooled.engine)
    path = f"{MOUNT}/bridge-sessions/{bridge_session_id}/stream"
    viewers = [_BridgeViewer(pooled.app, path, use) for _ in range(POOL_SIZE + 1)]
    try:
        await _wait_started(pooled.engine, viewers)
        async with asyncio.timeout(PROMPT_SECONDS):
            while min(viewer.count(": keepalive") for viewer in viewers) < 5:
                await asyncio.sleep(0.01)

        ordinary = _Exchange(pooled.app, "/ordinary")
        async with asyncio.timeout(PROMPT_SECONDS):
            await ordinary.task
        assert ordinary.status == 200

        events = [
            {"eventType": "response.output_text.delta", "textPreview": f"part {n}"}
            for n in range(1, 251)
        ]
        quiet_until = time.monotonic()
        await store.append_events(bridge_session_id, events)
        committed = time.monotonic()
        async with asyncio.timeout(PROMPT_SECONDS):
            while min(viewer.count("event: bridge_event") for viewer in viewers) < 250:
                await asyncio.sleep(0.01)
        await store.mark_terminal("idem-pool-journal", status="completed")
        async with asyncio.timeout(PROMPT_SECONDS):
            await asyncio.gather(*(viewer.task for viewer in viewers))
    finally:
        await _close(viewers)

    for viewer in viewers:
        # No connection stays checked out while a viewer is sent anything.
        # The task sending its chunks is the one that checked out its reads.
        assert not any(held for _, held, _, _ in viewer.chunks)
        assert all(use.checkouts[sender] > 5 for sender in viewer.senders)
        quiet = [
            statements
            for chunk, _, statements, arrived in viewer.chunks
            if chunk == ": keepalive\n\n" and arrived < quiet_until
        ]
        # Each quiet poll between keepalives is one statement.
        assert len(quiet) >= 5
        assert {later - earlier for earlier, later in zip(quiet, quiet[1:])} == {1}
        first_event = next(
            arrived for chunk, _, _, arrived in viewer.chunks if "bridge_event" in chunk
        )
        assert first_event - committed < 2.0
        assert viewer.count("event: bridge_event") == 250
        assert viewer.count("event: terminal") == 1
        assert "event: terminal" in viewer.chunks[-1][0]
    assert pooled.engine.pool.checkedout() == 0, pooled.engine.pool.status()
