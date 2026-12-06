"""The API process's one Temporal client.

Application startup creates a single ``TemporalClientAdapter`` on
``app.state`` and connects it. Routes take it through
:func:`get_temporal_client_adapter`, and startup and background work receive
it as an argument, so the process opens one Temporal connection and requests
reuse it instead of paying connection setup.
"""

from __future__ import annotations

import asyncio
import logging

from starlette.requests import HTTPConnection

from moonmind.config.settings import settings
from moonmind.workflows.temporal.client import TemporalClientAdapter

logger = logging.getLogger(__name__)

# One connect attempt costs at most this long, so a Temporal outage holds
# startup closed for one timeout instead of one per startup step.
TEMPORAL_CONNECT_TIMEOUT_SECONDS = 25


def get_temporal_client_adapter(connection: HTTPConnection) -> TemporalClientAdapter:
    """FastAPI dependency: the API process's Temporal client adapter."""

    return connection.app.state.temporal_client_adapter


async def temporal_reachable(adapter: TemporalClientAdapter, *, deferred: str) -> bool:
    """Connect ``adapter`` with one bounded attempt and report whether it worked.

    An adapter that is already connected returns at once. A failed attempt
    logs one warning naming the Temporal endpoint, the failure, and what
    ``deferred`` says waits for the next attempt.
    """

    try:
        async with asyncio.timeout(TEMPORAL_CONNECT_TIMEOUT_SECONDS):
            await adapter.get_client()
    except TimeoutError:
        reason = f"no answer within {TEMPORAL_CONNECT_TIMEOUT_SECONDS} s"
    except (
        Exception
    ) as exc:  # noqa: BLE001 - every connect failure is reported the same way
        # Connect errors carry only the endpoint and transport detail; the
        # client is built from address and namespace, never credentials.
        reason = f"{type(exc).__name__}: {exc}"
    else:
        return True
    logger.warning(
        "Temporal is unreachable at %s (namespace %s): %s. %s",
        settings.temporal.address,
        settings.temporal.namespace,
        reason,
        deferred,
    )
    return False


__all__ = [
    "TEMPORAL_CONNECT_TIMEOUT_SECONDS",
    "get_temporal_client_adapter",
    "temporal_reachable",
]
