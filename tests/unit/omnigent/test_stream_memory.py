"""A turn's events stay bounded in memory and are never lost or repeated."""

from __future__ import annotations

import asyncio
import json
import threading
from contextlib import suppress
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import func, select

from api_service.db.models import OmnigentBridgeSessionEvent, TemporalArtifact
from moonmind.omnigent import execute
from moonmind.omnigent.bridge_store import JOURNAL_TAIL_KEY
from moonmind.omnigent.stream_queue import StreamQueue
from tests.helpers.omnigent_children import child_created
from tests.helpers.omnigent_journal import restored_events
from tests.unit.omnigent.test_execute import (
    _ACTIVE_JOURNAL_WRITE,
    _durable_journal_harness,
    _index_rows_without_evidence,
    _stream_request,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.timeout(60)]

IDLE = {"type": "session.status", "status": "idle"}
ANSWER = {
    "id": "current-assistant",
    "type": "message",
    "data": {
        "role": "assistant",
        "content": [{"type": "output_text", "text": "Working"}],
    },
}


def _marked_user(message: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": "marked-user",
        "type": "message",
        "data": {"role": "user", "content": [message]},
    }


# Omnigent closes the stream of a reader that has this many events waiting, and
# discards all of them.
PROVIDER_BACKLOG = 1024


def _delta(index: int) -> dict[str, Any]:
    return {"type": "response.output_text.delta", "delta": f"token-{index}"}


class _Provider:
    """One session, whose frames a test sends while the turn runs."""

    def __init__(self) -> None:
        self.outbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue(PROVIDER_BACKLOG)
        self.posted = asyncio.Event()
        self.posts: list[dict[str, Any]] = []
        self.delivered: list[dict[str, Any]] = []
        self.snapshots = 0
        self.settled = False

    async def send(self, *frames: dict[str, Any]) -> None:
        for frame in frames:
            # Raises QueueFull where Omnigent would drop the reader.
            self.outbox.put_nowait(frame)
            await asyncio.sleep(0)

    async def snapshot(self) -> dict[str, Any]:
        return {
            "status": "idle" if self.settled else "running",
            "active_response_id": None if self.settled else "response-1",
            "items": [_marked_user(self.posts[0])] if self.settled else [ANSWER],
        }

    def client(self) -> type:
        provider = self

        class Client:
            def __init__(self, **_: object) -> None:
                pass

            async def list_agents(self):
                return {"items": [{"id": "agent-1", "name": "codex-native-ui"}]}

            async def create_session(self, _payload):
                return {"id": "session-1"}

            async def post_event(self, _session_id, payload):
                provider.posts.append(payload)
                provider.posted.set()
                return {}

            async def stream_events(self, _session_id):
                await provider.posted.wait()
                while True:
                    frame = await provider.outbox.get()
                    provider.delivered.append(frame)
                    yield frame

            async def get_session(self, _session_id, **_):
                if not provider.posts:
                    return {"status": "idle", "items": []}
                provider.snapshots += 1
                return await provider.snapshot()

            async def interrupt(self, _session_id):
                return {}

            async def stop_session(self, _session_id):
                provider.settled = True
                return {}

        return Client


@pytest_asyncio.fixture
async def turn(monkeypatch, tmp_path):
    """A provider session and the real store and artifacts behind its turn."""

    harness = await _durable_journal_harness(monkeypatch, tmp_path)
    harness.provider = _Provider()
    monkeypatch.setenv("OMNIGENT_ENABLED", "true")
    monkeypatch.setenv("OMNIGENT_SERVER_URL", "https://omnigent.test")
    monkeypatch.setattr(execute, "OmnigentHttpClient", harness.provider.client())

    async def settle(**_kwargs):
        return "completed", {"status": "idle", "summary": "done", "items": []}

    monkeypatch.setattr(execute, "_await_marked_turn_terminal", settle)
    harness.run = lambda: asyncio.create_task(
        execute.run_omnigent_execution(
            _stream_request("memory"),
            artifact_gateway=harness.gateway,
            run_store=harness.store,
        )
    )
    before = asyncio.all_tasks()
    yield harness
    leftover = asyncio.all_tasks() - before - {asyncio.current_task()}
    await harness.engine.dispose()
    assert not leftover


async def _indexed(turn) -> int:
    """How many provider events are committed, index row included."""
    event = OmnigentBridgeSessionEvent
    async with turn.sessions() as session:
        return await session.scalar(
            select(func.count())
            .select_from(event)
            .where(event.direction != "moonmind_system")
        )


async def _committed(turn) -> list[dict[str, Any]]:
    """The raw frames that a worker lost right now would leave behind."""
    row = await turn.store.get_existing("idem-memory")
    if row is None:
        return []
    raw, _normalized = await restored_events(
        artifact_gateway=turn.gateway,
        durable_row=row,
        batches=await turn.store.read_journal_batches(row.bridge_session_id),
    )
    return raw


async def _until(condition) -> None:
    async with asyncio.timeout(20):
        while not await condition():
            await asyncio.sleep(0.01)


async def _final_journal(turn) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    row = await turn.store.get_existing("idem-memory")
    assert await _index_rows_without_evidence(turn, row.bridge_session_id) == []
    raw = await turn.gateway.read_text(row.raw_events_ref)
    normalized = await turn.gateway.read_text(row.normalized_events_ref)
    return [*map(json.loads, raw.splitlines())], [
        *map(json.loads, normalized.splitlines())
    ]


async def _manifest(turn) -> dict[str, Any]:
    async with turn.sessions() as session:
        [artifact_id] = [
            artifact.artifact_id
            for artifact in await session.scalars(select(TemporalArtifact))
            if artifact.metadata_json["name"].endswith("capture_manifest.json")
        ]
    return json.loads(await turn.gateway.read_text(f"artifact:{artifact_id}"))


@pytest.mark.parametrize("waiting_for", ["terminal_poll", "upload"])
async def test_the_journal_keeps_reading_while_the_turn_waits(
    monkeypatch, turn, waiting_for
):
    """Omnigent drops a reader that falls behind, with everything it had waiting."""

    release = asyncio.Event()
    provider = turn.provider
    decisions = 0

    async def settle(**_kwargs):
        nonlocal decisions
        decisions += 1
        if decisions == 1 and waiting_for == "terminal_poll":
            await release.wait()
            return None
        return "completed", {"status": "idle", "summary": "done", "items": []}

    write_text = turn.gateway.write_text

    async def upload(*, name, **kwargs):
        if waiting_for == "upload" and _ACTIVE_JOURNAL_WRITE.match(name):
            await release.wait()
        return await write_text(name=name, **kwargs)

    monkeypatch.setattr(execute, "_await_marked_turn_terminal", settle)
    monkeypatch.setattr(turn.gateway, "write_text", upload)
    running = turn.run()
    sent = [IDLE] if waiting_for == "terminal_poll" else []
    await provider.send(*sent)
    for start in range(0, 2000, 500):
        burst = [_delta(index) for index in range(start, start + 500)]
        await provider.send(*burst)
        sent += burst

        async def all_committed():
            return await _indexed(turn) == len(sent)

        # Every frame is committed while the wait is still going on.
        await _until(all_committed)
    assert not release.is_set()
    release.set()
    # These arrive just before the turn's outcome and belong to it.
    sent += [_delta(2000), IDLE, _delta(2001)]
    await provider.send(*sent[-3:])
    result = await running

    assert result.metadata["normalizedStatus"] == "completed"
    raw, normalized = await _final_journal(turn)
    assert raw[: len(sent) - 1] == sent[:-1]
    assert raw == provider.delivered
    assert [event["sequence"] for event in normalized] == list(range(1, len(raw) + 2))
    assert normalized[-1]["type"] == "session.final_snapshot"
    assert len(provider.posts) == 1


@pytest.mark.parametrize("revoked", [False, True], ids=["cancelled", "revoked"])
async def test_stopping_with_a_full_queue(monkeypatch, turn, revoked):
    """A cancelled turn saves what it received. A revoked worker writes nothing."""

    monkeypatch.setattr(
        "moonmind.omnigent.activity_ownership.delivery_was_revoked", lambda: revoked
    )
    provider = turn.provider
    database = asyncio.Event()
    staged = []
    stage = turn.store.stage_journal_batch

    async def slow_database(session_id, batch, **kwargs):
        await database.wait()
        await stage(session_id, batch, **kwargs)
        staged.append(batch)

    monkeypatch.setattr(turn.store, "stage_journal_batch", slow_database)

    async def flood():
        for index in range(5000):
            frame = _delta(index)
            if index == 5:
                frame = child_created("child-1", parent="session-1")
            if index == 900:
                frame = {"type": "response.failed", "response": {"id": "lost"}}
            await provider.outbox.put(frame)

    flooding = asyncio.create_task(flood())
    running = turn.run()
    seen = -1
    while seen != len(provider.delivered) or not seen:
        seen = len(provider.delivered)
        await asyncio.sleep(0.1)
    # Beside the full queue, one batch is being committed and one frame waits.
    in_hand = execute._JOURNAL_FLUSH_MAX_EVENTS + 1
    assert seen <= execute._STREAM_QUEUE_MAX_EVENTS + in_hand

    running.cancel()
    asyncio.get_running_loop().call_later(0.1, database.set)
    with pytest.raises(asyncio.CancelledError):
        async with asyncio.timeout(20):
            await running
    flooding.cancel()
    with suppress(asyncio.CancelledError):
        await flooding
    assert len(provider.posts) == 1

    if revoked:
        assert staged == []
        # The retry owns the session and the journal, and posts nothing again.
        provider.outbox = asyncio.Queue(PROVIDER_BACKLOG)
        await provider.send(_delta(0), IDLE)
        result = await turn.run()
        assert result.metadata["normalizedStatus"] == "completed"
        assert len(provider.posts) == 1
        raw, _normalized = await _final_journal(turn)
        assert raw == [_delta(0), IDLE]
        return
    assert len(provider.delivered) == seen
    raw = await _committed(turn)
    assert raw == provider.delivered
    assert (await _manifest(turn))["childSessions"] == 1
    assert "response.failed" in [event["type"] for event in raw]


async def test_a_failed_journal_releases_a_producer_that_waits_for_space(
    monkeypatch, turn
):
    provider = turn.provider
    monkeypatch.setattr(execute, "_STREAM_QUEUE_MAX_EVENTS", 8)
    monkeypatch.setattr(execute, "_JOURNAL_FLUSH_MAX_EVENTS", 1)
    fail = asyncio.Event()

    async def lost_database(*_args, **_kwargs):
        await fail.wait()
        raise RuntimeError("database connection lost")

    monkeypatch.setattr(turn.store, "stage_journal_batch", lost_database)
    running = turn.run()
    await provider.send(*[_delta(index) for index in range(40)])
    while len(provider.delivered) < 10:
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.05)
    assert len(provider.delivered) == 10
    fail.set()
    with pytest.raises(RuntimeError, match="database connection lost"):
        async with asyncio.timeout(20):
            await running


@pytest.mark.parametrize("lost_at", ["staged", "sealed"])
async def test_worker_loss_keeps_child_and_failure_evidence(monkeypatch, turn, lost_at):
    """The retry recovers the turn's failure from the journal, on either side of a seal."""

    class WorkerLost(BaseException):
        pass

    monkeypatch.setattr(
        execute, "_JOURNAL_CHUNK_MAX_EVENTS", 8 if lost_at == "staged" else 1
    )
    provider = turn.provider
    snapshot = provider.snapshot

    async def lose_worker():
        async def journal_settled():
            row = await turn.store.get_existing("idem-memory")
            return lost_at == "staged" or JOURNAL_TAIL_KEY not in row.metadata_

        await _until(journal_settled)
        raise WorkerLost()

    monkeypatch.setattr(provider, "snapshot", lose_worker)
    frames = [
        child_created("child-1", parent="session-1"),
        *[_delta(index) for index in range(8)],
        {
            "type": "session.status",
            "status": "failed",
            "conversation_id": "session-1",
            "error": {"code": "native_turn_error", "message": "provider gave up"},
        },
    ]
    running = turn.run()
    await provider.send(*frames)
    with pytest.raises(WorkerLost):
        await running
    row = await turn.store.get_existing("idem-memory")
    assert (JOURNAL_TAIL_KEY in row.metadata_) == (lost_at == "staged")
    assert await _committed(turn) == frames

    monkeypatch.setattr(provider, "snapshot", snapshot)
    provider.settled = True
    result = await turn.run()

    assert result.failure_class == "execution_error"
    assert result.provider_error_code == "native_turn_error"
    assert len(provider.posts) == 1
    raw, normalized = await _final_journal(turn)
    assert raw == frames
    assert [event["type"] for event in normalized[: len(frames)]] == [
        frame["type"] for frame in frames
    ]
    assert (await _manifest(turn))["childSessions"] == 1


async def test_only_silence_makes_a_stream_idle(monkeypatch, turn):
    """Frames that need no action still show that the provider is working."""

    monkeypatch.setattr(execute, "_TERMINAL_RECONCILIATION_INTERVAL_SECONDS", 0.3)
    provider = turn.provider
    running = turn.run()
    await provider.posted.wait()
    for index in range(20):
        await provider.send(_delta(index))
        await asyncio.sleep(0.05)
    assert provider.snapshots == 0
    await asyncio.sleep(0.5)
    assert provider.snapshots
    await provider.send(IDLE)
    assert (await running).metadata["normalizedStatus"] == "completed"


async def test_a_retry_reads_history_one_chunk_at_a_time(monkeypatch, turn):
    """Recovery cost in memory must not grow with the turn's length."""

    class WorkerLost(BaseException):
        pass

    monkeypatch.setattr(execute, "_JOURNAL_CHUNK_MAX_EVENTS", 16)
    provider = turn.provider
    capture = execute._build_capture_bundle

    async def lose_worker(**_kwargs):
        raise WorkerLost()

    monkeypatch.setattr(execute, "_build_capture_bundle", lose_worker)
    running = turn.run()
    await provider.send(*[_delta(index) for index in range(200)], IDLE)
    with pytest.raises(WorkerLost):
        await running
    monkeypatch.setattr(execute, "_build_capture_bundle", capture)

    async def no_full_index_read(*_args, **_kwargs):
        raise AssertionError("a retry loaded the whole event index")

    list_events = turn.store.list_events
    monkeypatch.setattr(turn.store, "list_events", no_full_index_read)
    observed = []
    observe = execute._JournaledTurnEvidence.observe_normalized
    indexed = []
    append_events = turn.store.append_events

    def record(self, events):
        observed.append(len(events))
        observe(self, events)

    async def count(session_id, events):
        indexed.append(len(events))
        return await append_events(session_id, events)

    monkeypatch.setattr(execute._JournaledTurnEvidence, "observe_normalized", record)
    monkeypatch.setattr(turn.store, "append_events", count)
    reads = turn.operations["get_bytes"]
    history = turn.operations["put_bytes"]
    await provider.send(_delta(200), IDLE)
    result = await turn.run()
    monkeypatch.setattr(turn.store, "list_events", list_events)

    assert result.metadata["normalizedStatus"] == "completed"
    assert sum(observed) == 202
    # A chunk closes with the flush that fills it.
    assert max(observed) <= 16 + execute._JOURNAL_FLUSH_MAX_EVENTS
    # Older chunks were indexed before the newest one could exist.
    assert sum(indexed) < 80
    # Once to recover the turn's state and once for the final journal.
    assert turn.operations["get_bytes"] - reads <= 2.2 * history
    raw, normalized = await _final_journal(turn)
    assert raw == [*[_delta(i) for i in range(200)], IDLE, _delta(200), IDLE]
    assert [event["type"] for event in normalized[201:]] == [
        "session.final_snapshot",
        "stream.resume_gap",
        "response.output_text.delta",
        "session.status",
        "session.final_snapshot",
    ]


@pytest.mark.parametrize("kind", ["raw", "normalized"])
async def test_a_consolidated_journal_is_read_in_whole_lines(monkeypatch, turn, kind):
    """A deployment joins a live turn's chunks into one artifact of any size."""

    from moonmind.omnigent import bridge_artifacts

    monkeypatch.setattr(bridge_artifacts, "_WHOLE_READ_MAX_BYTES", 100)
    monkeypatch.setattr(bridge_artifacts, "_READ_PIECE_BYTES", 37)
    events = [{"type": "note", "text": f"{index} é✓ " * index} for index in range(40)]
    lines = [json.dumps(event, ensure_ascii=False) for event in events]
    request = _stream_request("consolidated")

    async def whole():
        # Older journals may lack the last newline.
        yield "\n".join(lines)

    ref = await turn.gateway.write_pieces(
        request=request,
        name=f"runtime.omnigent.sse.{kind}.00000040.jsonl",
        pieces=whole(),
        link_type=f"runtime.omnigent.sse.{kind}",
        content_type="application/x-ndjson",
    )

    async def no_whole_read(*_args, **_kwargs):
        raise AssertionError("a large journal was read whole")

    monkeypatch.setattr(turn.gateway, "read_bytes", no_whole_read)
    pieces = [piece async for piece in execute._journal_text(turn.gateway, ref)]
    assert len(pieces) > 10
    assert all(piece.endswith("\n") for piece in pieces)
    assert [json.loads(line) for line in "".join(pieces).splitlines()] == events


async def test_a_cancelled_large_read_stays_a_cancellation(monkeypatch, turn):
    """The read runs in a thread, which a cancellation cannot interrupt."""

    from moonmind.omnigent import bridge_artifacts
    from moonmind.workflows.temporal.artifacts import LocalTemporalArtifactStore

    ref = await turn.gateway.write_text(
        request=_stream_request("slow-read"),
        name="journal.jsonl",
        payload="x" * 200,
        link_type="runtime.omnigent.sse.raw",
    )
    monkeypatch.setattr(bridge_artifacts, "_WHOLE_READ_MAX_BYTES", 100)
    reading, release, closed = (threading.Event() for _ in range(3))

    def read_chunks(_self, _storage_key, **_kwargs):
        try:
            yield b"x" * 100
            reading.set()
            release.wait(10)
            yield b"x" * 100
        finally:
            closed.set()

    monkeypatch.setattr(LocalTemporalArtifactStore, "read_chunks", read_chunks)

    async def read():
        return [piece async for piece in turn.gateway.read_pieces(ref)]

    running = asyncio.create_task(read())
    assert await asyncio.to_thread(reading.wait, 10)
    running.cancel()
    try:
        with pytest.raises(asyncio.CancelledError):
            await running
    finally:
        release.set()
    del running
    assert await asyncio.to_thread(closed.wait, 10)


async def test_a_full_queue_makes_the_producer_wait():
    queue = StreamQueue(max_items=2, max_bytes=100)
    await queue.put("a", 40)
    await queue.put("b", 40)
    third = asyncio.create_task(queue.put("c", 40))
    await asyncio.sleep(0)
    assert not third.done()
    assert await queue.get() == "a"
    await third
    by_size = asyncio.create_task(queue.put("d", 70))
    assert await queue.get() == "b"
    await asyncio.sleep(0)
    assert not by_size.done()
    assert await queue.get() == "c"
    await by_size
    assert await queue.get() == "d"
    assert (queue.peak_items, queue.peak_bytes) == (2, 80)
    # Nothing would ever make room for an item above the limit.
    await queue.put("oversized", 1000)
    assert await queue.get() == "oversized"


async def test_an_ended_queue_delivers_what_waits_before_its_error():
    queue = StreamQueue(max_items=1, max_bytes=100)
    await queue.put("first")
    blocked = asyncio.create_task(queue.put("taken from the stream"))
    await asyncio.sleep(0)
    blocked.cancel()
    with pytest.raises(asyncio.CancelledError):
        await blocked
    queue.end(ValueError("stream lost"))
    queue.end()
    assert [await queue.get(), await queue.get()] == ["first", "taken from the stream"]
    with pytest.raises(ValueError, match="stream lost"):
        await queue.get()


async def test_an_abandoned_queue_blocks_nobody():
    queue = StreamQueue(max_items=1, max_bytes=100)
    await queue.put("first")
    blocked = asyncio.create_task(queue.put("second"))
    await asyncio.sleep(0)
    queue.abandon()
    await blocked
    await queue.put("third")
    assert queue.empty()
