"""Aggregate generic-host capacity and cold-launch admission.

Source issue: MoonLadderStudios/MoonMind#3878 (invariant 7).

Provider Profile capacity governs how many workflows one provider credential
admits. It says nothing about how many on-demand Docker hosts may exist at
once, and nothing about how many of those hosts may begin a cold launch at
once. A deployment-selected provider ceiling must therefore be admitted
against two further limits before a container is created:

* an aggregate ceiling on concurrently allocated generic hosts, and
* a separately bounded cold-launch rate.

Both limits are evaluated against the durable host-lease ledger, so every
worker, every Activity retry, and every restarted process observes the same
counts. An in-process semaphore could not: two agent-runtime workers would each
admit up to their own limit.

There is deliberately no automatic machine-resource accounting here. Fixed
per-container limits are enforced directly by Docker; this module only bounds
how many hosts exist and how fast cold launches start.

Waiting is the caller's job. This module only reports a decision and how long
to wait, so the AgentRun workflow can hold the wait as durable workflow state
instead of occupying a long-running execution Activity slot (invariant 6).
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Mapping, Callable

logger = logging.getLogger(__name__)

#: Host lease statuses that still own a container or its cleanup authority.
ACTIVE_HOST_LEASE_STATUSES = ("allocating", "ready", "cleanup_pending")
#: A lease row exists only because a launch was started for it, so the
#: cold-launch window counts rows by age and never by current status. Counting
#: only live statuses let a launch that failed or finished cleanup inside the
#: window stop being evidence, so repeated short-lived failures each observed
#: an empty window and bypassed the burst limit entirely (#3878).

#: Serializes the count-and-admit pair for generic host admission. Two
#: allocators that only read counts both observe a free slot and both insert,
#: so neither the aggregate ceiling nor the burst limit is actually enforced
#: under the concurrency this change enables (#3878). The key is a fixed
#: constant: it names the generic-host domain and never carries a
#: provider, credential, host, or repository identity.
GENERIC_HOST_ADMISSION_LOCK_KEY = 3878001

#: Layer names are low-cardinality by construction: they never carry a
#: provider, credential, host, or repository identity (#3878 AC11).
LIMITING_LAYER_HOST_CAPACITY = "generic_host_capacity"
LIMITING_LAYER_COLD_LAUNCH_RATE = "generic_host_cold_launch_rate"
LIMITING_LAYER_STORAGE_PRESSURE = "storage_pressure"


@dataclass(frozen=True)
class GenericHostCapacityDecision:
    """One admission verdict for a generic host allocation."""

    admitted: bool
    limiting_layer: str | None
    active_hosts: int
    host_capacity: int
    recent_cold_launches: int
    cold_launch_burst: int
    cold_launch_window_seconds: int
    retry_after_seconds: int
    #: Retained for payload compatibility; always False now that there is no
    #: resource-admission layer that could report an unsatisfiable request.
    unsatisfiable: bool = False
    storage_pressure: Mapping[str, Any] | None = None

    def as_payload(self) -> dict[str, Any]:
        """Return the compact, identity-free projection for workflow history."""

        return {
            "admitted": self.admitted,
            "limitingLayer": self.limiting_layer,
            "activeHosts": self.active_hosts,
            "hostCapacity": self.host_capacity,
            "recentColdLaunches": self.recent_cold_launches,
            "coldLaunchBurst": self.cold_launch_burst,
            "coldLaunchWindowSeconds": self.cold_launch_window_seconds,
            "retryAfterSeconds": self.retry_after_seconds,
            "unsatisfiable": self.unsatisfiable,
            **({"storagePressure": dict(self.storage_pressure)} if self.storage_pressure is not None else {}),
        }

    @property
    def waiting_reason(self) -> str:
        """Return an operator-facing reason naming the actual limiting layer."""

        if self.admitted:
            return "Generic host capacity is available."
        if self.limiting_layer == LIMITING_LAYER_STORAGE_PRESSURE:
            evidence = self.storage_pressure or {}
            return (f"Waiting for storage headroom; limiting filesystem={evidence.get('limitingFilesystem')}; "
                    f"workspace_free_bytes={evidence.get('workspaceFreeBytes')}; host_free_bytes={evidence.get('hostFreeBytes')}.")
        if self.limiting_layer == LIMITING_LAYER_COLD_LAUNCH_RATE:
            return (
                "Waiting for generic host cold-launch capacity; "
                f"missing_condition={LIMITING_LAYER_COLD_LAUNCH_RATE}; "
                f"launches_in_window={self.recent_cold_launches}; "
                f"cold_launch_burst={self.cold_launch_burst}; "
                f"window_seconds={self.cold_launch_window_seconds}."
            )
        return (
            "Waiting for generic host capacity; "
            f"missing_condition={LIMITING_LAYER_HOST_CAPACITY}; "
            f"active_hosts={self.active_hosts}; "
            f"host_capacity={self.host_capacity}."
        )


def evaluate_generic_host_capacity(
    *,
    active_hosts: int,
    recent_cold_launches: int,
    host_capacity: int,
    cold_launch_burst: int,
    cold_launch_window_seconds: int,
) -> GenericHostCapacityDecision:
    """Return the admission verdict for one generic host allocation.

    The aggregate ceiling is checked first: when the host count is already
    full, reporting the cold-launch layer would send the operator after the
    wrong limit.
    """

    if active_hosts >= host_capacity:
        return GenericHostCapacityDecision(
            admitted=False,
            limiting_layer=LIMITING_LAYER_HOST_CAPACITY,
            active_hosts=active_hosts,
            host_capacity=host_capacity,
            recent_cold_launches=recent_cold_launches,
            cold_launch_burst=cold_launch_burst,
            cold_launch_window_seconds=cold_launch_window_seconds,
            # A host is released by cleanup, not by a clock, so re-check on the
            # cold-launch window rather than inventing a longer backoff.
            retry_after_seconds=cold_launch_window_seconds,
        )
    if recent_cold_launches >= cold_launch_burst:
        return GenericHostCapacityDecision(
            admitted=False,
            limiting_layer=LIMITING_LAYER_COLD_LAUNCH_RATE,
            active_hosts=active_hosts,
            host_capacity=host_capacity,
            recent_cold_launches=recent_cold_launches,
            cold_launch_burst=cold_launch_burst,
            cold_launch_window_seconds=cold_launch_window_seconds,
            retry_after_seconds=cold_launch_window_seconds,
        )
    return GenericHostCapacityDecision(
        admitted=True,
        limiting_layer=None,
        active_hosts=active_hosts,
        host_capacity=host_capacity,
        recent_cold_launches=recent_cold_launches,
        cold_launch_burst=cold_launch_burst,
        cold_launch_window_seconds=cold_launch_window_seconds,
        retry_after_seconds=0,
    )


class GenericHostCapacityAdmission:
    """Evaluate aggregate host and cold-launch limits against the durable ledger."""

    def __init__(
        self,
        *,
        session_factory: Any,
        host_capacity: int,
        cold_launch_burst: int,
        cold_launch_window_seconds: int,
        read_settings_override: bool = False,
        storage_pressure_checker: Callable[[], Mapping[str, Any]] | None = None,
    ) -> None:
        if host_capacity < 1:
            raise ValueError("host_capacity must be positive")
        if cold_launch_burst < 1:
            raise ValueError("cold_launch_burst must be positive")
        if cold_launch_window_seconds < 1:
            raise ValueError("cold_launch_window_seconds must be positive")
        self._session_factory = session_factory
        self._host_capacity = host_capacity
        self._cold_launch_burst = cold_launch_burst
        self._cold_launch_window_seconds = cold_launch_window_seconds
        self._read_settings_override = read_settings_override
        self._storage_pressure_checker = storage_pressure_checker

    @classmethod
    def from_environment(
        cls,
        *,
        session_factory: Any,
        env: Mapping[str, Any] | None = None,
        read_settings_override: bool = True,
    ) -> "GenericHostCapacityAdmission":
        from moonmind.omnigent.settings import (
            generic_host_capacity,
            generic_host_cold_launch_burst,
            generic_host_cold_launch_window_seconds,
        )

        from moonmind.workflows.temporal.runtime.docker_storage_maintenance import DockerStorageMaintenanceConfig, observe_storage_pressure
        source = os.environ if env is None else env
        storage_config = DockerStorageMaintenanceConfig.from_env(source) if source.get("MOONMIND_AGENT_RUNTIME_STORE") else None
        return cls(
            session_factory=session_factory,
            storage_pressure_checker=(lambda: observe_storage_pressure(storage_config).to_dict()) if storage_config else None,
            host_capacity=generic_host_capacity(env=env),
            cold_launch_burst=generic_host_cold_launch_burst(env=env),
            cold_launch_window_seconds=(
                generic_host_cold_launch_window_seconds(env=env)
            ),
            read_settings_override=read_settings_override,
        )

    async def _effective_host_capacity_within(self, session: Any) -> int:
        """Resolve the active aggregate host limit inside ``session``.

        When enabled (default for ``from_environment``), an active instance
        override saved in Settings takes precedence over the environment
        baseline without requiring a worker restart.
        """

        if not self._read_settings_override:
            return self._host_capacity

        from sqlalchemy import select

        from api_service.db.models import SettingsOverride
        from moonmind.omnigent.settings import (
            OMNIGENT_GENERIC_HOST_CAPACITY_SETTING_KEY,
            OMNIGENT_GENERIC_HOST_MAX_CAPACITY,
        )

        result = await session.execute(
            select(SettingsOverride.value_json).where(
                SettingsOverride.scope.is_(None),
                SettingsOverride.key == OMNIGENT_GENERIC_HOST_CAPACITY_SETTING_KEY,
                SettingsOverride.is_reset.is_(False),
            )
        )
        override_value = result.scalar_one_or_none()
        if override_value is None:
            return self._host_capacity
        if (
            isinstance(override_value, int)
            and not isinstance(override_value, bool)
            and 1 <= override_value <= OMNIGENT_GENERIC_HOST_MAX_CAPACITY
        ):
            return override_value
        logger.warning(
            "Ignoring invalid %s settings override %r; using baseline host_capacity=%s",
            OMNIGENT_GENERIC_HOST_CAPACITY_SETTING_KEY,
            override_value,
            self._host_capacity,
        )
        return self._host_capacity

    async def observe(
        self, *, now: datetime | None = None
    ) -> tuple[int, int]:
        """Return (active hosts, cold launches inside the current window)."""

        async with self._session_factory() as session:
            return await self.observe_within(session, now=now)

    async def observe_within(
        self, session: Any, *, now: datetime | None = None
    ) -> tuple[int, int]:
        """Count active hosts and in-window launches inside ``session``."""

        from sqlalchemy import func, or_, select

        from api_service.db.models import OmnigentHostLeaseRecordV2

        observed_at = now or datetime.now(UTC)
        window_start = observed_at - timedelta(
            seconds=self._cold_launch_window_seconds
        )
        active_on_demand = (
            select(func.count())
            .select_from(OmnigentHostLeaseRecordV2)
            .where(
                OmnigentHostLeaseRecordV2.status.in_(ACTIVE_HOST_LEASE_STATUSES),
                # Cleanup remains owed after expiry; a completed cleanup is the
                # evidence that releases its physical reservation.
                or_(
                    OmnigentHostLeaseRecordV2.expires_at.is_(None),
                    OmnigentHostLeaseRecordV2.expires_at > observed_at,
                    OmnigentHostLeaseRecordV2.status == "cleanup_pending",
                ),
            )
        )
        recent_on_demand = (
            select(func.count())
            .select_from(OmnigentHostLeaseRecordV2)
            .where(
                OmnigentHostLeaseRecordV2.created_at >= window_start,
            )
        )
        active = await session.execute(active_on_demand)
        recent = await session.execute(recent_on_demand)
        return int(active.scalar() or 0), int(recent.scalar() or 0)

    @staticmethod
    async def lock_for_admission(session: Any) -> None:
        """Serialize concurrent admissions for the caller's transaction.

        PostgreSQL takes a transaction-scoped advisory lock, so a second
        allocator blocks until the first has inserted its lease row and
        therefore counts it. SQLite serializes writes and has no advisory
        locks, so the surrounding transaction already provides the guarantee.
        """

        from sqlalchemy import text

        dialect = getattr(getattr(session, "bind", None), "dialect", None)
        name = getattr(dialect, "name", "") or ""
        if not name:
            engine = getattr(session, "get_bind", None)
            if callable(engine):
                try:
                    name = getattr(engine().dialect, "name", "") or ""
                except Exception:
                    name = ""
        if name.startswith("postgres"):
            await session.execute(
                text("SELECT pg_advisory_xact_lock(:key)"),
                {"key": GENERIC_HOST_ADMISSION_LOCK_KEY},
            )

    async def evaluate(
        self,
        *,
        already_allocated: bool = False,
        now: datetime | None = None,
    ) -> GenericHostCapacityDecision:
        """Return the current admission verdict.

        ``already_allocated`` is set when this execution's own host lease
        already exists — a retry or a resumed attempt must never be refused by
        the capacity it is already counted in.

        This read reserves nothing and is therefore advisory: passing it
        does not hold a host slot, and the durable allocation may still refuse
        a race the caller must return to waiting for.
        """

        if self._read_settings_override:
            async with self._session_factory() as session:
                active_hosts, recent_cold_launches = await self.observe_within(
                    session, now=now
                )
                host_capacity = await self._effective_host_capacity_within(session)
        else:
            # With no Settings override to read, the ledger count is the only
            # read, so it stays behind ``observe()`` for callers that supply
            # their own ledger instead of a session factory.
            active_hosts, recent_cold_launches = await self.observe(now=now)
            host_capacity = self._host_capacity
        return self._verdict(
            active_hosts=active_hosts,
            recent_cold_launches=recent_cold_launches,
            already_allocated=already_allocated,
            host_capacity=host_capacity,
        )

    async def evaluate_within(
        self,
        session: Any,
        *,
        already_allocated: bool = False,
        now: datetime | None = None,
    ) -> GenericHostCapacityDecision:
        """Return the admission verdict inside the caller's transaction.

        The caller must insert its durable lease row in this same
        transaction: counting in one transaction and reserving in another is
        the race this method exists to close (#3878).
        """

        await self.lock_for_admission(session)
        active_hosts, recent_cold_launches = await self.observe_within(
            session, now=now
        )
        host_capacity = await self._effective_host_capacity_within(session)
        return self._verdict(
            active_hosts=active_hosts,
            recent_cold_launches=recent_cold_launches,
            already_allocated=already_allocated,
            host_capacity=host_capacity,
        )

    def _verdict(
        self,
        *,
        active_hosts: int,
        recent_cold_launches: int,
        already_allocated: bool,
        host_capacity: int | None = None,
    ) -> GenericHostCapacityDecision:
        effective_capacity = (
            self._host_capacity if host_capacity is None else host_capacity
        )
        if already_allocated:
            # An execution counted in the ledger already holds its slot,
            # so it is never re-admitted against it.
            return GenericHostCapacityDecision(
                admitted=True,
                limiting_layer=None,
                active_hosts=active_hosts,
                host_capacity=effective_capacity,
                recent_cold_launches=recent_cold_launches,
                cold_launch_burst=self._cold_launch_burst,
                cold_launch_window_seconds=self._cold_launch_window_seconds,
                retry_after_seconds=0,
            )
        decision = evaluate_generic_host_capacity(
            active_hosts=active_hosts,
            recent_cold_launches=recent_cold_launches,
            host_capacity=effective_capacity,
            cold_launch_burst=self._cold_launch_burst,
            cold_launch_window_seconds=self._cold_launch_window_seconds,
        )
        if self._storage_pressure_checker is not None:
            evidence = self._storage_pressure_checker()
            decision = replace(decision, storage_pressure=evidence)
            if evidence.get("critical") is True:
                decision = replace(decision, admitted=False, limiting_layer=LIMITING_LAYER_STORAGE_PRESSURE, retry_after_seconds=30)
        return decision


__all__ = [
    "ACTIVE_HOST_LEASE_STATUSES",
    "LIMITING_LAYER_COLD_LAUNCH_RATE",
    "LIMITING_LAYER_HOST_CAPACITY",
    "GenericHostCapacityAdmission",
    "GenericHostCapacityDecision",
    "evaluate_generic_host_capacity",
]
