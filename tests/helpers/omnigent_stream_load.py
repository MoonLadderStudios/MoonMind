"""Measure one long Omnigent turn in a process of its own.

``python -m tests.helpers.omnigent_stream_load --frames 1000 --condition outage``
prints one JSON object. The turn runs through the production entry point with
the real bridge store (SQLite by default), artifact service and a file store that uploads
in parts as S3 does. Only the provider is simulated, and it hands over frames
as fast as they are read.

Conditions:

- ``slow_observer``: session snapshots are slow, frequent, and once very slow.
- ``outage``: object storage refuses writes during the middle of the turn.
- ``retry``: the worker is lost after the last frame, and only the second
  attempt, which recovers the turn, is measured.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import tempfile
import time
from pathlib import Path
from typing import Any

import pytest

from moonmind.omnigent import execute
from moonmind.workflows.temporal.artifacts import (
    LocalTemporalArtifactStore,
    TemporalArtifactService,
    TemporalArtifactStorageFullError,
)
from tests.helpers.omnigent_children import child_created
from tests.unit.omnigent.test_execute import _durable_journal_harness, _stream_request

CONDITIONS = ("slow_observer", "outage", "retry")
CHILD_AT = 10
FRAME_TEXT = "x" * 300


class WorkerLost(BaseException):
    """The process that ran the attempt is gone."""


class PartStore(LocalTemporalArtifactStore):
    """A file store that takes large objects in parts, and can refuse writes."""

    supports_multipart = True

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.full = False
        self.refused = 0
        self.written = 0
        self.read = 0

    def _accept(self, payload: bytes) -> None:
        if self.full:
            self.refused += 1
            raise TemporalArtifactStorageFullError("art", operation="write_complete")
        self.written += len(payload)

    def write_bytes(self, storage_key, payload, **kwargs):
        self._accept(payload)
        super().write_bytes(storage_key, payload, **kwargs)

    def read_bytes(self, storage_key):
        payload = super().read_bytes(storage_key)
        self.read += len(payload)
        return payload

    def read_chunks(self, storage_key, **kwargs):
        for chunk in super().read_chunks(storage_key, **kwargs):
            self.read += len(chunk)
            yield chunk

    def _part(self, upload_id: str, number: int) -> Path:
        return self.root / f"{upload_id}.{number:05d}"

    def create_multipart_upload(self, *, storage_key, content_type=None):
        return storage_key.replace("/", "_")

    def upload_multipart_part(self, *, storage_key, upload_id, part_number, payload):
        self._accept(payload)
        self._part(upload_id, part_number).write_bytes(payload)
        return str(part_number)

    def complete_multipart_upload(self, *, storage_key, upload_id, parts):
        target = self.resolve_storage_key(storage_key)
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("wb") as handle:
            for part in parts:
                path = self._part(upload_id, part["part_number"])
                handle.write(path.read_bytes())
                path.unlink()

    def abort_multipart_upload(self, *, storage_key, upload_id):
        for path in self.root.glob(f"{upload_id}.*"):
            path.unlink()


def _memory_kib(field: str) -> int:
    for line in Path("/proc/self/status").read_text().splitlines():
        if line.startswith(f"{field}:"):
            return int(line.split()[1])
    raise RuntimeError(f"{field} is missing from /proc/self/status")


def _process_io() -> dict[str, int]:
    lines = Path("/proc/self/io").read_text().splitlines()
    return {key: int(value) for key, value in (line.split(":") for line in lines)}


async def measure(
    frames: int, condition: str, root: Path, database_url: str | None = None
) -> dict[str, Any]:
    monkeypatch = pytest.MonkeyPatch()
    harness = await _durable_journal_harness(monkeypatch, root, database_url)
    blobs = PartStore(root / "parts")
    blobs.root.mkdir()
    monkeypatch.setattr(
        TemporalArtifactService,
        "_build_store_from_settings",
        staticmethod(lambda: blobs),
    )
    state: dict[str, Any] = {
        "attempt": 0,
        "posts": 0,
        "delivered": 0,
        "committed": 0,
        "high_water": 0,
        "snapshots": 0,
    }
    settled = {"slow_poll": False}

    class Client:
        def __init__(self, **_: object) -> None:
            pass

        async def list_agents(self):
            return {"items": [{"id": "agent-1", "name": "codex-native-ui"}]}

        async def create_session(self, _payload):
            return {"id": "session-1"}

        async def post_event(self, _session_id, _payload):
            state["posts"] += 1
            return {}

        async def stream_events(self, _session_id):
            while not state["posts"]:
                await asyncio.sleep(0.001)
            if state["attempt"] == 2:
                yield {"type": "session.status", "status": "idle"}
                return
            for index in range(frames):
                state["delivered"] += 1
                state["high_water"] = max(
                    state["high_water"], state["delivered"] - state["committed"]
                )
                yield self._frame(index)
                # One turn of the event loop for each frame, as a socket read is.
                await asyncio.sleep(0)
            yield {"type": "session.status", "status": "idle"}

        @staticmethod
        def _frame(index: int) -> dict[str, Any]:
            if index == CHILD_AT:
                return child_created("child-1", parent="session-1")
            if condition == "slow_observer" and index == frames // 4:
                return {"type": "session.status", "status": "idle"}
            if condition == "slow_observer" and index % 250 == 249:
                return {"type": "session.terminal.activity", "id": f"paint-{index}"}
            return {
                "type": "response.output_text.delta",
                "delta": f"{index:08d}{FRAME_TEXT}",
            }

        async def get_session(self, _session_id):
            state["snapshots"] += 1
            if not state["posts"]:
                return {"status": "idle", "items": []}
            if condition == "slow_observer":
                await asyncio.sleep(0.05)
            return {
                "status": "running",
                "active_response_id": "response-1",
                "items": [
                    {"id": "answer", "type": "message", "data": {"role": "assistant"}}
                ],
            }

    stage = harness.store.stage_journal_batch

    async def count_staged(session_id, batch, **kwargs):
        await stage(session_id, batch, **kwargs)
        state["committed"] += batch.raw.count("\n")
        blobs.full = condition == "outage" and (
            frames // 10 < state["committed"] < frames * 6 // 10
        )

    async def settle(**_kwargs):
        if condition == "slow_observer" and not settled["slow_poll"]:
            # The first candidate end of the turn is watched, then rejected.
            settled["slow_poll"] = True
            await asyncio.sleep(2)
            return None
        return "completed", {"status": "idle", "summary": "done", "items": []}

    monkeypatch.setenv("OMNIGENT_ENABLED", "true")
    monkeypatch.setenv("OMNIGENT_SERVER_URL", "https://omnigent.test")
    monkeypatch.setattr(execute, "OmnigentHttpClient", Client)
    monkeypatch.setattr(execute, "_await_marked_turn_terminal", settle)
    monkeypatch.setattr(execute, "_TERMINAL_RECONCILIATION_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(execute, "_JOURNAL_STORAGE_RETRY_DELAYS_SECONDS", (0.05,))
    monkeypatch.setattr(harness.store, "stage_journal_batch", count_staged)

    async def run():
        state["attempt"] += 1
        return await execute.run_omnigent_execution(
            _stream_request("load"),
            artifact_gateway=harness.gateway,
            run_store=harness.store,
        )

    if condition == "retry":
        capture = execute._build_capture_bundle

        async def lose_worker(**_kwargs):
            raise WorkerLost()

        monkeypatch.setattr(execute, "_build_capture_bundle", lose_worker)
        try:
            await run()
        except WorkerLost:
            pass
        monkeypatch.setattr(execute, "_build_capture_bundle", capture)

    history = {"written": blobs.written, "read": blobs.read}
    Path("/proc/self/clear_refs").write_text("5")
    resting = _memory_kib("VmRSS")
    process_io = _process_io()
    started = time.monotonic()
    result = await run()
    seconds = time.monotonic() - started
    peak = _memory_kib("VmHWM")
    process_io = {key: value - process_io[key] for key, value in _process_io().items()}
    storage = {
        "written": blobs.written - history["written"],
        "read": blobs.read - history["read"],
    }

    row = await harness.store.get_existing("idem-load")
    expected = [Client._frame(index) for index in range(frames)]
    saved: dict[str, list[dict[str, Any]]] = {}
    for kind in ("raw", "normalized"):
        text = await harness.gateway.read_text(getattr(row, f"{kind}_events_ref"))
        saved[kind] = [json.loads(line) for line in text.splitlines()]
    manifest = json.loads(
        await harness.gateway.read_text(result.metadata["captureManifestRef"])
    )
    indexed = await harness.store.list_events(row.bridge_session_id)
    await harness.engine.dispose()
    monkeypatch.undo()
    return {
        "frames": frames,
        "condition": condition,
        "seconds": round(seconds, 1),
        "queue_high_water_frames": state["high_water"],
        "resting_rss_kib": resting,
        "peak_rss_growth_kib": peak - resting,
        "storage_bytes_written": storage["written"],
        "storage_bytes_read": storage["read"],
        "storage_writes_refused": blobs.refused,
        "process_io": process_io,
        "snapshot_reads": state["snapshots"],
        "posts": state["posts"],
        "status": result.metadata["normalizedStatus"],
        "raw_frames_in_order": [
            event.get("delta") or event.get("id") or event["type"]
            for event in saved["raw"][:frames]
        ]
        == [
            frame.get("delta") or frame.get("id") or frame["type"] for frame in expected
        ],
        "raw_frames_saved": len(saved["raw"]),
        "normalized_events_saved": len(saved["normalized"]),
        "provider_events_indexed": sum(
            event.direction != "moonmind_system" for event in indexed
        ),
        "last_event": saved["normalized"][-1]["type"],
        "children": manifest["childSessions"],
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--frames", type=int, required=True)
    parser.add_argument("--condition", choices=CONDITIONS, required=True)
    options = parser.parse_args()
    with tempfile.TemporaryDirectory() as root:
        print(
            json.dumps(
                asyncio.run(measure(options.frames, options.condition, Path(root)))
            )
        )


if __name__ == "__main__":
    main()
