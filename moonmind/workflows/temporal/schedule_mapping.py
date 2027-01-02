"""Mapping helpers for MoonMind schedule policies → Temporal SDK types.

Pure functions — no I/O, no SDK client calls.  These translate the
MoonMind policy vocabulary (overlap mode, catchup mode, jitter, etc.)
into ``temporalio.client`` schedule dataclasses.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from uuid import UUID

from temporalio.client import (
    ScheduleOverlapPolicy,
    SchedulePolicy,
    ScheduleSpec,
    ScheduleState,
)

# ---------------------------------------------------------------------------
# Overlap policy
# ---------------------------------------------------------------------------

_OVERLAP_MAP: dict[str, ScheduleOverlapPolicy] = {
    "skip": ScheduleOverlapPolicy.SKIP,
    "allow": ScheduleOverlapPolicy.ALLOW_ALL,
    "buffer_one": ScheduleOverlapPolicy.BUFFER_ONE,
    "cancel_previous": ScheduleOverlapPolicy.CANCEL_OTHER,
}

def map_overlap_policy(mode: str) -> ScheduleOverlapPolicy:
    """Map a MoonMind overlap mode string to a Temporal ``ScheduleOverlapPolicy``.

    Raises ``ValueError`` for unrecognised modes.
    """
    normalised = mode.strip().lower()
    try:
        return _OVERLAP_MAP[normalised]
    except KeyError:
        raise ValueError(
            f"Unknown overlap mode {mode!r}; expected one of {sorted(_OVERLAP_MAP)}"
        ) from None

# ---------------------------------------------------------------------------
# Catchup / backfill window
# ---------------------------------------------------------------------------

_CATCHUP_MAP: dict[str, timedelta] = {
    "none": timedelta(0),
    "last": timedelta(minutes=15),
    "all": timedelta(days=365),
}

def map_catchup_window(mode: str) -> timedelta:
    """Map a MoonMind catchup mode to a ``catchup_window`` timedelta.

    Raises ``ValueError`` for unrecognised modes.
    """
    normalised = mode.strip().lower()
    try:
        return _CATCHUP_MAP[normalised]
    except KeyError:
        raise ValueError(
            f"Unknown catchup mode {mode!r}; expected one of {sorted(_CATCHUP_MAP)}"
        ) from None

# ---------------------------------------------------------------------------
# Composite builders
# ---------------------------------------------------------------------------

def build_schedule_spec(
    cron: str,
    timezone: str = "UTC",
    jitter_seconds: int = 0,
) -> ScheduleSpec:
    """Build a ``ScheduleSpec`` from MoonMind-level inputs."""
    return ScheduleSpec(
        cron_expressions=[cron],
        jitter=timedelta(seconds=max(0, jitter_seconds)),
        time_zone_name=timezone,
    )

def build_schedule_policy(
    overlap_mode: str = "skip",
    catchup_mode: str = "last",
) -> SchedulePolicy:
    """Build a ``SchedulePolicy`` from MoonMind-level inputs."""
    return SchedulePolicy(
        overlap=map_overlap_policy(overlap_mode),
        catchup_window=map_catchup_window(catchup_mode),
    )

def build_schedule_state(
    enabled: bool = True,
    note: str = "",
) -> ScheduleState:
    """Build a ``ScheduleState`` from MoonMind-level inputs."""
    return ScheduleState(
        paused=not enabled,
        note=note,
    )

# ---------------------------------------------------------------------------
# ID conventions
# ---------------------------------------------------------------------------

def make_schedule_id(definition_id: UUID) -> str:
    """Return the Temporal Schedule ID for a recurring task definition."""
    return f"mm-schedule:{definition_id}"

def make_scheduled_workflow_id_base(definition_id: UUID) -> str:
    """Return the workflow-ID base for schedule-spawned runs.

    Temporal appends the scheduled timestamp to this action ID when a Schedule
    starts a workflow, producing a unique workflow ID per time slot.
    """
    return f"mm:{definition_id}"


# Shared lexical boundary for native occurrence identities; the Python parser
# additionally validates the timestamp as a calendar date.
SCHEDULED_WORKFLOW_ID_PATTERN = (
    r"^mm:([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})-"
    r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?Z)$"
)


def scheduled_definition_id(workflow_id: str) -> UUID | None:
    """Recognize only the product scheduler's complete occurrence identity."""
    match = re.fullmatch(SCHEDULED_WORKFLOW_ID_PATTERN, workflow_id)
    if match is None:
        return None
    try:
        datetime.fromisoformat(match[2])
        return UUID(match[1])
    except ValueError:
        return None


def scheduled_input_scope(definition_id: UUID, root_id: str) -> str:
    """Existing execution-link grant scope for one immutable saved revision."""
    return f"mm-schedule-input:{definition_id}:{root_id}"

__all__ = [
    "build_schedule_policy",
    "build_schedule_spec",
    "build_schedule_state",
    "make_schedule_id",
    "make_scheduled_workflow_id_base",
    "map_catchup_window",
    "map_overlap_policy",
    "scheduled_definition_id",
    "SCHEDULED_WORKFLOW_ID_PATTERN",
    "scheduled_input_scope",
]
