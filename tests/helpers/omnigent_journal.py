"""Read and supply Omnigent event journals without a running turn."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Sequence
from types import SimpleNamespace
from typing import Any

from moonmind.omnigent.bridge_store import JournalBatch
from moonmind.omnigent.execute import _ActiveJournal


class SavedJournal:
    """A finished turn's event history, as the capture reads it."""

    def __init__(
        self,
        raw: Sequence[dict[str, Any]] = (),
        normalized: Sequence[dict[str, Any]] = (),
    ) -> None:
        self._events = {"raw": list(raw), "normalized": list(normalized)}
        self.event_count = len(normalized)

    async def read(self, kind: str) -> AsyncIterator[str]:
        for event in self._events[kind]:
            yield json.dumps(event) + "\n"


class StagedBatches:
    """The unsealed tail of one bridge row, and what a retry indexes again."""

    def __init__(self, batches: Sequence[JournalBatch] = ()) -> None:
        self.batches = list(batches)
        self.indexed: list[dict[str, Any]] = []

    async def stage_journal_batch(self, _session_id, batch, **_kwargs) -> None:
        self.batches.append(batch)

    async def journal_windows(self, _session_id) -> list[tuple[int, int | None]]:
        return [(0, None)] if self.batches else []

    async def read_journal_batches(
        self, _session_id, *, start: int = 0, end: int | None = None
    ) -> list[JournalBatch]:
        return [
            batch
            for batch in self.batches
            if batch.start >= start and (end is None or batch.start < end)
        ]

    async def append_events(self, _session_id, events) -> None:
        self.indexed.extend(events)


async def restored_events(
    *,
    artifact_gateway: Any,
    durable_row: Any,
    batches: Sequence[JournalBatch] = (),
    store: StagedBatches | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return the raw and normalized events that a retry recovers from a row."""

    raw: list[dict[str, Any]] = []
    normalized: list[dict[str, Any]] = []

    def observe_raw(first_index: int, events: list[dict[str, Any]]) -> None:
        assert first_index == len(raw)
        raw.extend(events)

    await _ActiveJournal(
        artifact_gateway=artifact_gateway,
        request=None,
        run_store=store or StagedBatches(batches),
        bridge_session_id="restored",
    ).restore(
        durable_row,
        SimpleNamespace(observe_normalized=normalized.extend, observe_raw=observe_raw),
    )
    return raw, normalized
