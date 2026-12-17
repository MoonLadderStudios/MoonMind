"""A bounded, ordered hand-off between two tasks of one Omnigent turn."""

from __future__ import annotations

import asyncio
from collections import deque
from typing import Any


class StreamQueue:
    """Pass items to one consumer within a count limit and a size limit.

    A full queue makes ``put`` wait, so a slow consumer slows the producer
    instead of filling the worker's memory. Neither side can strand the other:
    ``end`` needs no free space, and after ``abandon`` nothing waits for a
    consumer that is gone.
    """

    def __init__(self, *, max_items: int, max_bytes: int) -> None:
        self._max_items = max_items
        self._max_bytes = max_bytes
        self._items: deque[tuple[Any, int]] = deque()
        self._bytes = 0
        self._ended = False
        self._abandoned = False
        self._readable = asyncio.Event()
        self._writable = asyncio.Event()
        self.error: BaseException | None = None
        self.peak_items = 0
        self.peak_bytes = 0

    def empty(self) -> bool:
        return not self._items

    @property
    def newest(self) -> Any | None:
        """The last item still waiting, for a producer that can extend it."""
        return self._items[-1][0] if self._items else None

    async def put(self, item: Any, size: int = 0) -> None:
        # An item over the size limit on its own is admitted once nothing else
        # waits: no amount of waiting would make it fit.
        while (
            self._items
            and not self._abandoned
            and (
                len(self._items) >= self._max_items
                or self._bytes + size > self._max_bytes
            )
        ):
            self._writable.clear()
            try:
                await self._writable.wait()
            except asyncio.CancelledError:
                # The producer took this item from its source, so nobody else
                # can supply it again. It goes over the limit instead.
                self._append(item, size)
                raise
        self._append(item, size)

    def _append(self, item: Any, size: int) -> None:
        if self._abandoned:
            return
        self._items.append((item, size))
        self._bytes += size
        self.peak_items = max(self.peak_items, len(self._items))
        self.peak_bytes = max(self.peak_bytes, self._bytes)
        self._readable.set()

    async def get(self) -> Any | None:
        """Return the next item, or None after the last one.

        An error the producer ended with is raised in its place in the order.
        """
        while not self._items:
            if self._ended:
                if self.error is not None:
                    raise self.error
                return None
            self._readable.clear()
            await self._readable.wait()
        item, size = self._items.popleft()
        self._bytes -= size
        self._writable.set()
        return item

    def end(self, error: BaseException | None = None) -> None:
        """Say that no item follows. The first call decides how the queue ends."""
        if not self._ended:
            self._ended = True
            self.error = error
            self._readable.set()

    def abandon(self) -> None:
        """Drop what waits and every later item: the consumer has stopped."""
        self._abandoned = True
        self._items.clear()
        self._bytes = 0
        self._writable.set()


__all__ = ["StreamQueue"]
