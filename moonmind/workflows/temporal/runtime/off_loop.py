"""Run blocking Activity work off the worker's shared event loop."""

from __future__ import annotations

import asyncio
import contextlib
import threading
from collections.abc import Callable
from functools import partial
from typing import Any, TypeVar

_T = TypeVar("_T")


async def run_sync_until_stopped(
    call: Callable[..., _T],
    *args: Any,
    cancellation_requested: threading.Event | None = None,
    **kwargs: Any,
) -> _T:
    """Run ``call`` in a thread and keep ownership until the thread exits.

    Workers run async Activities without an Activity executor, so every
    Activity in a process shares one event loop: a tree walk, copy, delete or
    extraction on it stops heartbeats and control Activities for every other
    run. A thread cannot be interrupted, so a cancelled caller still waits for
    it: workspace mutation must not overlap the next attempt on that
    workspace. ``cancellation_requested`` is set on cancellation for calls that
    can stop cooperatively.
    """

    worker = asyncio.get_running_loop().run_in_executor(None, partial(call, *args, **kwargs))
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        if cancellation_requested is not None:
            cancellation_requested.set()
        while not worker.done():
            try:
                await asyncio.shield(worker)
            except asyncio.CancelledError:
                # Repeated Activity cancellation must not orphan the worker.
                continue
        with contextlib.suppress(BaseException):
            worker.result()
        raise
