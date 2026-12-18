"""Journal reads of quiet and busy bridge streams, against the real store.

A stream learns whether its session ended from the journal read itself, so a
quiet poll is one statement in one short session on every transport, and the
session row is loaded once, after the final event
(MoonLadderStudios/MoonMind#5754). Reauthorization is a separate read on a
fixed cadence and is left out of these counts.
"""

from __future__ import annotations

import asyncio
import json
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker
from starlette.datastructures import QueryParams
from starlette.websockets import WebSocketDisconnect

from api_service.api.routers import omnigent_bridge as bridge
from api_service.db.models import OmnigentBridgeSession, OmnigentBridgeSessionEvent
from moonmind.omnigent.bridge_events import build_omnigent_bridge_event
from moonmind.omnigent.bridge_store import OmnigentBridgeSessionStore
from moonmind.schemas.agent_runtime_models import AgentExecutionRequest

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.integration_ci]

BRIDGE_SESSION_ID = "brs-query-load"
CHAT_BINDING_ID = "chatb_query_load"
PROVIDER_SESSION_ID = "sess-query-load"
IDEMPOTENCY_KEY = "idem-query-load"
QUIET_POLLS = 20
TRANSPORTS = ("observability_sse", "native_sse", "websocket")
# Selects of the whole session row name every column; the journal read
# names only the status.
WHOLE_SESSION_ROW = "omnigent_bridge_sessions.workspace"

_REQUEST = AgentExecutionRequest(
    agentKind="external",
    agentId="omnigent",
    correlationId="corr-query-load",
    idempotencyKey=IDEMPOTENCY_KEY,
)


class _Journal:
    """The real store over SQLite, counting the readers' statements and sessions.

    The journal writer's own statements, made while it appends or ends the
    session, are left out.
    """

    def __init__(self, engine: Any, sessions: Any) -> None:
        self.statements: list[str] = []
        self.scopes = 0
        self.open_scopes = 0
        self._sessions = sessions
        self._appended = 0
        self._writer: asyncio.Task | None = None
        event.listen(engine.sync_engine, "before_cursor_execute", self._on_sql)
        self.store = OmnigentBridgeSessionStore(self._session)

    def _reading(self) -> bool:
        return self._writer is None or asyncio.current_task() is not self._writer

    def _on_sql(self, conn, cursor, statement, parameters, context, executemany):
        if self._reading():
            self.statements.append(" ".join(statement.split()))

    @asynccontextmanager
    async def _session(self):
        counted = self._reading()
        self.scopes += counted
        self.open_scopes += counted
        try:
            async with self._sessions() as session:
                yield session
        finally:
            self.open_scopes -= counted

    @asynccontextmanager
    async def _writing(self):
        self._writer = asyncio.current_task()
        try:
            yield
        finally:
            self._writer = None

    def whole_row_reads(self, since: int = 0) -> int:
        return sum(WHOLE_SESSION_ROW in sql for sql in self.statements[since:])

    async def append(self, count: int = 1) -> None:
        """Commit ``count`` assistant deltas, as the journal writer does."""

        events = []
        for _ in range(count):
            self._appended += 1
            events.append(
                build_omnigent_bridge_event(
                    payload={
                        "type": "response.output_text.delta",
                        "delta": f"part {self._appended} ",
                    },
                    sequence=self._appended,
                    request=_REQUEST,
                    omnigent_session_id=PROVIDER_SESSION_ID,
                    bridge_session_id=BRIDGE_SESSION_ID,
                ).event
            )
        async with self._writing():
            await self.store.append_events(BRIDGE_SESSION_ID, events)

    async def end(self) -> None:
        async with self._writing():
            await self.store.mark_terminal(
                IDEMPOTENCY_KEY,
                status="completed",
                terminal_refs={"summary": "done", "diagnosticsRef": "artifact://diag"},
            )


@pytest_asyncio.fixture
async def journal(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/journal.db")
    async with engine.begin() as connection:
        await connection.run_sync(OmnigentBridgeSession.__table__.create)
        await connection.run_sync(OmnigentBridgeSessionEvent.__table__.create)
    sessions = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with sessions() as session:
        session.add(
            OmnigentBridgeSession(
                bridge_session_id=BRIDGE_SESSION_ID,
                chat_binding_id=CHAT_BINDING_ID,
                provider="omnigent",
                compatibility_profile="omnigent.server.v1",
                moonmind_workflow_id="mm:query-load",
                moonmind_agent_run_id="run-query-load",
                idempotency_key=IDEMPOTENCY_KEY,
                omnigent_endpoint_ref="endpoint",
                omnigent_session_id=PROVIDER_SESSION_ID,
                host_type="managed",
                status="running",
                workspace="/work/query-load",
                effective_launch_snapshot_json={"profile": "p" * 400},
                metadata_={"summary": "s" * 200},
                terminal_refs={},
            )
        )
        await session.commit()
    async with sessions() as session:
        row = await session.get(OmnigentBridgeSession, BRIDGE_SESSION_ID)

    async def authorized(**_kwargs: Any) -> Any:
        return row

    async def transcript_grant(_row: Any, _user: Any) -> Any:
        return SimpleNamespace(capabilities={"viewTranscript": True})

    monkeypatch.setattr(bridge, "_resolve_and_authorize_chat_binding", authorized)
    monkeypatch.setattr(bridge, "_effective_capabilities", transcript_grant)
    # Not zero: a zero wait cancels the WebSocket's read of its client unrun.
    monkeypatch.setattr(bridge, "_BRIDGE_STREAM_POLL_SECONDS", 0.001)
    monkeypatch.setattr(bridge, "_BRIDGE_STREAM_MAX_IDLE_POLLS", QUIET_POLLS)
    monkeypatch.setattr(bridge, "_FACADE_STREAM_REAUTH_EVERY_POLLS", 10**9)
    yield _Journal(engine, sessions)
    await engine.dispose()


class _Viewer:
    """One client of a transport; ``outputs`` records what it was sent.

    Each output is ``(kind, value, statements, open scopes, time)``. A quiet
    poll ends in ``wait``: an SSE keepalive, or a WebSocket read of the
    client. The viewer leaves at the idle cap or when told to.
    """

    def __init__(self, journal: _Journal, transport: str, *, cursor: int = 0):
        self.journal = journal
        self.transport = transport
        self.cursor = cursor
        self.outputs: list[tuple[str, Any, int, int, float]] = []
        self.leave = asyncio.Event()

    def _record(self, kind: str, value: Any = None) -> None:
        self.outputs.append(
            (
                kind,
                value,
                len(self.journal.statements),
                self.journal.open_scopes,
                time.monotonic(),
            )
        )

    def kinds(self) -> list[str]:
        return [output[0] for output in self.outputs]

    def first(self, kind: str) -> tuple[str, Any, int, int, float]:
        return next(output for output in self.outputs if output[0] == kind)

    async def is_disconnected(self) -> bool:
        return self.leave.is_set()

    async def run(self) -> None:
        if self.transport == "observability_sse":
            async for kind, sequence, value in bridge._iter_bridge_event_journal(
                request=self,
                store=self.journal.store,
                bridge_session_id=BRIDGE_SESSION_ID,
                after=self.cursor,
            ):
                if kind == "bridge_event":
                    self._record("event", sequence)
                elif kind == "terminal":
                    self._record("terminal", bridge._terminal_envelope(value).status)
                else:
                    self._record("wait" if kind == "keepalive" else kind)
        elif self.transport == "native_sse":
            async for frame in bridge._stream_workflow_chat_events(
                request=self,
                chat_binding_id=CHAT_BINDING_ID,
                bridge_session_id=BRIDGE_SESSION_ID,
                provider_session_id=PROVIDER_SESSION_ID,
                response_provider_session_id=PROVIDER_SESSION_ID,
                initial_cursor=self.cursor,
                user=object(),
                service=None,
                store=self.journal.store,
            ):
                if frame.startswith("id: "):
                    self._record("event", int(frame.split("\n", 1)[0][4:]))
                elif frame == ": keepalive\n\n":
                    self._record("wait")
                elif frame == "data: [DONE]\n\n":
                    self._record("done")
                else:
                    data = json.loads(frame.split("data: ", 1)[1])
                    self._record("terminal", data["status"])
        else:
            await bridge._stream_workflow_chat_events_websocket(
                websocket=_Socket(self),
                chat_binding_id=CHAT_BINDING_ID,
                match=SimpleNamespace(
                    operation=SimpleNamespace(name="stream_events"),
                    params={"session_id": CHAT_BINDING_ID},
                ),
                user=object(),
                service=None,
                store=self.journal.store,
            )


class _Socket:
    headers = {"origin": "http://testserver", "host": "testserver"}
    state = SimpleNamespace()

    def __init__(self, viewer: _Viewer) -> None:
        self.viewer = viewer
        self.query_params = QueryParams(f"cursor={viewer.cursor}")

    async def accept(self) -> None:
        pass

    async def send_json(self, message: dict[str, Any]) -> None:
        if message["type"] == "bridge_event":
            self.viewer._record("event", message["sequence"])
        else:
            self.viewer._record(message["type"], message["data"].get("status"))

    async def receive_text(self) -> str:
        if self.viewer.leave.is_set():
            raise WebSocketDisconnect(code=1001)
        self.viewer._record("wait")
        # As the SSE idle cap: the client leaves after the last quiet poll.
        if self.viewer.kinds().count("wait") >= bridge._BRIDGE_STREAM_MAX_IDLE_POLLS:
            raise WebSocketDisconnect(code=1001)
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    async def close(self, code: int = 1000, reason: str | None = None) -> None:
        self.viewer._record("close", code)


async def _wait_for(predicate, *, seconds: float = 5.0) -> None:
    async with asyncio.timeout(seconds):
        while not predicate():
            await asyncio.sleep(0.001)


@pytest.mark.parametrize("transport", TRANSPORTS)
async def test_a_quiet_poll_is_one_statement_in_one_session(journal, transport):
    viewer = _Viewer(journal, transport)

    await viewer.run()

    assert viewer.kinds() == ["wait"] * QUIET_POLLS
    assert len(journal.statements) == QUIET_POLLS
    assert journal.scopes == QUIET_POLLS
    assert journal.whole_row_reads() == 0
    # No session is open while the stream waits for its client or next poll.
    assert {output[3] for output in viewer.outputs} == {0}


async def test_quiet_viewers_on_every_transport_add_one_statement_per_poll(journal):
    viewers = [_Viewer(journal, transport) for transport in TRANSPORTS]

    await asyncio.gather(*(viewer.run() for viewer in viewers))

    for viewer in viewers:
        assert viewer.kinds() == ["wait"] * QUIET_POLLS
    assert len(journal.statements) == len(viewers) * QUIET_POLLS
    assert journal.scopes == len(viewers) * QUIET_POLLS
    assert journal.whole_row_reads() == 0


@pytest.mark.parametrize("transport", TRANSPORTS)
async def test_a_burst_is_read_in_pages_without_the_session_row(journal, transport):
    await journal.append(250)
    base = len(journal.statements)
    viewer = _Viewer(journal, transport)

    await viewer.run()

    assert [output[1] for output in viewer.outputs if output[0] == "event"] == list(
        range(1, 251)
    )
    # Three pages of at most 100 rows, each a bounds read and a page read.
    assert viewer.first("wait")[2] - base == 6
    assert journal.whole_row_reads(base) == 0


@pytest.mark.parametrize("transport", TRANSPORTS)
async def test_a_new_event_reaches_a_quiet_viewer_within_one_poll(
    journal, transport, monkeypatch
):
    poll_seconds = 0.01
    monkeypatch.setattr(bridge, "_BRIDGE_STREAM_POLL_SECONDS", poll_seconds)
    monkeypatch.setattr(bridge, "_BRIDGE_STREAM_MAX_IDLE_POLLS", 10**6)
    viewer = _Viewer(journal, transport)
    running = asyncio.create_task(viewer.run())
    try:
        await _wait_for(lambda: viewer.kinds().count("wait") >= 3)
        await journal.append()
        committed = time.monotonic()
        await _wait_for(lambda: "event" in viewer.kinds())
    finally:
        viewer.leave.set()
        await asyncio.wait_for(running, 5)

    # Delivery follows the next poll; the bound leaves room for a slow runner.
    assert viewer.first("event")[4] - committed < 50 * poll_seconds
    assert "terminal" not in viewer.kinds()
    assert journal.whole_row_reads() == 0


@pytest.mark.parametrize("transport", TRANSPORTS)
async def test_an_event_committed_before_terminal_confirmation_comes_first(
    journal, transport
):
    await journal.append()
    await journal.end()
    real_page = journal.store.list_event_page

    async def page(bridge_session_id, *, after, limit):
        # The writer commits a final event after the page read saw the
        # session end, before the stream confirms nothing followed.
        if limit == 1 and journal._appended == 1:
            await journal.append()
        return await real_page(bridge_session_id, after=after, limit=limit)

    journal.store.list_event_page = page
    viewer = _Viewer(journal, transport)

    await viewer.run()

    kinds = [kind for kind in viewer.kinds() if kind not in {"done", "close"}]
    assert kinds == ["event", "event", "terminal"]
    assert [output[1] for output in viewer.outputs if output[0] == "event"] == [1, 2]
    assert viewer.first("terminal")[1] in {"completed", "idle"}
    assert journal.whole_row_reads() == 1


@pytest.mark.parametrize("transport", TRANSPORTS)
async def test_a_reconnect_resumes_after_its_cursor_and_ends_once(journal, transport):
    await journal.append(3)
    await journal.end()
    base = len(journal.statements)
    viewer = _Viewer(journal, transport, cursor=2)

    await viewer.run()

    kinds = [kind for kind in viewer.kinds() if kind not in {"done", "close"}]
    assert kinds == ["event", "terminal"]
    assert viewer.first("event")[1] == 3
    # Page, confirmation, then the session row for the terminal details.
    assert len(journal.statements) - base == 4
    assert journal.whole_row_reads(base) == 1
