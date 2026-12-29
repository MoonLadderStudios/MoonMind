"""Distinguish revoked Activity delivery from cancellation of the user's work.

Temporal owns delivery retry. A worker that loses delivery authority must not
stop a provider session or release its credentials; the durable binding and
bridge receipt remain the owners until a retry or fenced janitor takes over.
"""

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC

from temporalio import activity


@dataclass
class _JournalDelivery:
    identity: dict[str, str | int | None]
    revoked: bool = False


_journal_delivery: ContextVar[_JournalDelivery | None] = ContextVar(
    "omnigent_journal_delivery", default=None
)


@contextmanager
def journal_delivery_scope() -> Iterator[None]:
    """Share the server-issued delivery identity and revocation across its tasks."""
    delivery = None
    if activity.in_activity():
        info = activity.info()
        delivery = _JournalDelivery(
            {
                "namespace": info.namespace,
                "workflowId": info.workflow_id,
                "runId": info.workflow_run_id,
                "activityId": info.activity_id,
                "attempt": info.attempt,
                "scheduledAt": info.current_attempt_scheduled_time.astimezone(
                    UTC
                ).isoformat(),
            }
        )
    token = _journal_delivery.set(delivery)
    try:
        yield
    finally:
        _journal_delivery.reset(token)


def journal_delivery_identity() -> dict[str, str | int | None] | None:
    delivery = _journal_delivery.get()
    return delivery.identity if delivery is not None else None


def revoke_journal_delivery() -> None:
    """A successor has taken ownership: stop, never clean up its live session."""
    delivery = _journal_delivery.get()
    if delivery is not None:
        delivery.revoked = True
    raise asyncio.CancelledError("Omnigent journal delivery superseded")


def current_delivery_owner() -> dict[str, str] | None:
    """Supply server-owned ancestry at the runtime composition boundary."""
    if not activity.in_activity():
        return None
    info = activity.info()
    return {
        "namespace": info.namespace,
        "workflowId": info.workflow_id,
        "runId": info.workflow_run_id,
    }


def delivery_was_revoked() -> bool:
    """Read the journal fence or SDK reason, never infer it from error text."""
    delivery = _journal_delivery.get()
    if delivery is not None and delivery.revoked:
        return True
    if not activity.in_activity():
        return False
    details = activity.cancellation_details()
    return bool(
        details
        and not details.cancel_requested
        and (
            details.worker_shutdown
            or details.timed_out
            or details.paused
            or details.reset
            or details.not_found
        )
    )
