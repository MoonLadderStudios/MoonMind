"""Aggregate generic-host and cold-launch admission.

Source issue: MoonLadderStudios/MoonMind#3878 (invariant 7, AC7, AC11).

Provider Profile capacity says nothing about how many on-demand Docker
hosts may exist at once. These tests pin the two governed limits: an aggregate
ceiling on concurrently allocated hosts, and a separately bounded cold-launch
rate. There is no automatic machine-resource accounting; fixed per-container
limits are enforced directly by Docker.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from api_service.db.models import (
    Base,
    OmnigentHostBindingRecordV2,
    OmnigentHostLeaseRecordV2,
)
from moonmind.omnigent.host_capacity import (
    ACTIVE_HOST_LEASE_STATUSES,
    LIMITING_LAYER_COLD_LAUNCH_RATE,
    LIMITING_LAYER_HOST_CAPACITY,
    GenericHostCapacityAdmission,
    evaluate_generic_host_capacity,
)
from moonmind.omnigent.settings import (
    OMNIGENT_GENERIC_HOST_CAPACITY_ENV,
    OMNIGENT_GENERIC_HOST_COLD_LAUNCH_BURST_ENV,
    OMNIGENT_GENERIC_HOST_COLD_LAUNCH_WINDOW_ENV,
    OMNIGENT_GENERIC_HOST_DEFAULT_CAPACITY,
    OMNIGENT_GENERIC_HOST_DEFAULT_COLD_LAUNCH_BURST,
    OMNIGENT_GENERIC_HOST_DEFAULT_COLD_LAUNCH_WINDOW_SECONDS,
    generic_host_capacity,
    generic_host_cold_launch_burst,
    generic_host_cold_launch_window_seconds,
)


def _decision(
    *,
    active_hosts: int,
    recent_cold_launches: int = 0,
    host_capacity: int = 8,
    cold_launch_burst: int = 2,
    cold_launch_window_seconds: int = 30,
):
    return evaluate_generic_host_capacity(
        active_hosts=active_hosts,
        recent_cold_launches=recent_cold_launches,
        host_capacity=host_capacity,
        cold_launch_burst=cold_launch_burst,
        cold_launch_window_seconds=cold_launch_window_seconds,
    )


@pytest.mark.parametrize("host_capacity", [1, 2, 4, 8, 16])
def test_aggregate_ceiling_admits_exactly_capacity_hosts(host_capacity: int) -> None:
    """The ceiling is the same rule at every size; there is no special case."""

    for active in range(host_capacity):
        assert (
            _decision(active_hosts=active, host_capacity=host_capacity).admitted is True
        )

    refused = _decision(active_hosts=host_capacity, host_capacity=host_capacity)
    assert refused.admitted is False
    assert refused.limiting_layer == LIMITING_LAYER_HOST_CAPACITY


def test_cold_launch_burst_refuses_a_launch_storm_below_the_ceiling() -> None:
    """Spare steady-state room does not authorize simultaneous cold launches."""

    decision = _decision(
        active_hosts=2,
        recent_cold_launches=2,
        host_capacity=16,
        cold_launch_burst=2,
    )

    assert decision.admitted is False
    assert decision.limiting_layer == LIMITING_LAYER_COLD_LAUNCH_RATE
    assert decision.retry_after_seconds == 30


def test_full_host_count_reports_capacity_not_cold_launch_rate() -> None:
    """Naming the wrong layer sends the operator after the wrong limit."""

    decision = _decision(
        active_hosts=8,
        recent_cold_launches=8,
        host_capacity=8,
        cold_launch_burst=2,
    )

    assert decision.limiting_layer == LIMITING_LAYER_HOST_CAPACITY
    assert "active_hosts=8" in decision.waiting_reason
    assert "host_capacity=8" in decision.waiting_reason


def test_waiting_reasons_name_the_layer_without_identity() -> None:
    """AC11: the reason is low cardinality and carries no run-specific identity."""

    host_full = _decision(active_hosts=8, host_capacity=8)
    launch_full = _decision(
        active_hosts=1, recent_cold_launches=2, host_capacity=8, cold_launch_burst=2
    )

    assert (
        f"missing_condition={LIMITING_LAYER_HOST_CAPACITY}" in host_full.waiting_reason
    )
    assert (
        f"missing_condition={LIMITING_LAYER_COLD_LAUNCH_RATE}"
        in launch_full.waiting_reason
    )
    for reason in (host_full.waiting_reason, launch_full.waiting_reason):
        for identity in ("profile", "credential", "repository", "http", "://"):
            assert identity not in reason.lower()


def test_admitted_decision_carries_no_wait() -> None:
    decision = _decision(active_hosts=0)

    assert decision.admitted is True
    assert decision.limiting_layer is None
    assert decision.retry_after_seconds == 0
    assert decision.waiting_reason == "Generic host capacity is available."


def test_payload_projection_is_compact_and_serializable() -> None:
    payload = _decision(active_hosts=3, host_capacity=8).as_payload()

    assert payload == {
        "admitted": True,
        "limitingLayer": None,
        "activeHosts": 3,
        "hostCapacity": 8,
        "recentColdLaunches": 0,
        "coldLaunchBurst": 2,
        "coldLaunchWindowSeconds": 30,
        "retryAfterSeconds": 0,
        "unsatisfiable": False,
    }


class _FakeResult:
    def __init__(self, value: int) -> None:
        self._value = value

    def scalar(self) -> int:
        return self._value


class _FakeSession:
    def __init__(self, counts: list[int]) -> None:
        self._counts = list(counts)
        self.statements: list[object] = []

    async def execute(self, statement):
        self.statements.append(statement)
        return _FakeResult(self._counts.pop(0))

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def _session_factory(counts: list[int]):
    session = _FakeSession(counts)

    def factory():
        return session

    return factory, session


@pytest.mark.asyncio
async def test_admission_reads_the_durable_ledger_not_process_state() -> None:
    """Two workers must observe the same counts, so the ledger is the source."""

    factory, session = _session_factory([5, 1])
    admission = GenericHostCapacityAdmission(
        session_factory=factory,
        host_capacity=8,
        cold_launch_burst=2,
        cold_launch_window_seconds=30,
    )

    decision = await admission.evaluate()

    assert decision.admitted is True
    assert decision.active_hosts == 5
    assert decision.recent_cold_launches == 1
    assert len(session.statements) == 2


@pytest.mark.asyncio
async def test_already_allocated_run_is_never_refused_by_its_own_capacity() -> None:
    """A retry counted in the ledger must not be blocked by that same count."""

    factory, _ = _session_factory([8, 8])
    admission = GenericHostCapacityAdmission(
        session_factory=factory,
        host_capacity=8,
        cold_launch_burst=2,
        cold_launch_window_seconds=30,
    )

    decision = await admission.evaluate(already_allocated=True)

    assert decision.admitted is True
    assert decision.limiting_layer is None
    assert decision.active_hosts == 8


@pytest.mark.asyncio
async def test_admission_refuses_when_the_ledger_is_full() -> None:
    factory, _ = _session_factory([8, 0])
    admission = GenericHostCapacityAdmission(
        session_factory=factory,
        host_capacity=8,
        cold_launch_burst=2,
        cold_launch_window_seconds=30,
    )

    decision = await admission.evaluate()

    assert decision.admitted is False
    assert decision.limiting_layer == LIMITING_LAYER_HOST_CAPACITY


@pytest.mark.parametrize(
    ("host_capacity", "burst", "window"),
    [(0, 2, 30), (8, 0, 30), (8, 2, 0)],
)
def test_non_positive_limits_are_rejected_at_construction(
    host_capacity: int, burst: int, window: int
) -> None:
    with pytest.raises(ValueError):
        GenericHostCapacityAdmission(
            session_factory=lambda: None,
            host_capacity=host_capacity,
            cold_launch_burst=burst,
            cold_launch_window_seconds=window,
        )


def test_cleanup_pending_hosts_still_hold_capacity() -> None:
    """A host is released by cleanup completing, not by the run finishing."""

    assert "cleanup_pending" in ACTIVE_HOST_LEASE_STATUSES


def test_limits_default_without_configuration() -> None:
    assert generic_host_capacity(env={}) == OMNIGENT_GENERIC_HOST_DEFAULT_CAPACITY
    assert (
        generic_host_cold_launch_burst(env={})
        == OMNIGENT_GENERIC_HOST_DEFAULT_COLD_LAUNCH_BURST
    )
    assert (
        generic_host_cold_launch_window_seconds(env={})
        == OMNIGENT_GENERIC_HOST_DEFAULT_COLD_LAUNCH_WINDOW_SECONDS
    )


def test_limits_are_operator_configurable() -> None:
    env = {
        OMNIGENT_GENERIC_HOST_CAPACITY_ENV: "16",
        OMNIGENT_GENERIC_HOST_COLD_LAUNCH_BURST_ENV: "4",
        OMNIGENT_GENERIC_HOST_COLD_LAUNCH_WINDOW_ENV: "10",
    }

    assert generic_host_capacity(env=env) == 16
    assert generic_host_cold_launch_burst(env=env) == 4
    assert generic_host_cold_launch_window_seconds(env=env) == 10


@pytest.mark.parametrize("raw", ["0", "-1", "not-a-number", "2.5"])
def test_invalid_limits_fail_fast_instead_of_falling_back(raw: str) -> None:
    """A typo must not silently restore the default and oversubscribe a host."""

    with pytest.raises(ValueError, match=OMNIGENT_GENERIC_HOST_CAPACITY_ENV):
        generic_host_capacity(env={OMNIGENT_GENERIC_HOST_CAPACITY_ENV: raw})


# ---------------------------------------------------------------------------
# Count-and-reserve must be one operation (review finding on #3992)
# ---------------------------------------------------------------------------


class _FakeResult:
    def __init__(self, value: int) -> None:
        self._value = value

    def scalar(self) -> int:
        return self._value


class _CountingSession:
    """Records the statements a capacity evaluation issues in one transaction."""

    def __init__(self, *, active: int, recent: int) -> None:
        self._counts = [active, recent]
        self.statements: list[str] = []

    async def execute(self, statement, params=None):
        text = str(statement)
        self.statements.append(text)
        if "pg_advisory_xact_lock" in text:
            return _FakeResult(1)
        return _FakeResult(self._counts.pop(0))


@pytest.mark.asyncio
async def test_admission_counts_inside_the_callers_transaction() -> None:
    """Counting in one transaction and reserving in another is the race."""

    admission = GenericHostCapacityAdmission(
        session_factory=lambda: None,
        host_capacity=2,
        cold_launch_burst=8,
        cold_launch_window_seconds=30,
    )
    session = _CountingSession(active=2, recent=0)

    decision = await admission.evaluate_within(session)

    assert decision.admitted is False
    assert decision.limiting_layer == LIMITING_LAYER_HOST_CAPACITY
    # The counts came from the session the caller will insert into, not from a
    # separate read-only connection.
    assert len(session.statements) >= 2


@pytest.mark.asyncio
async def test_a_lease_row_in_the_window_is_launch_evidence_at_any_status() -> None:
    """A launch that already failed still consumed burst inside its window."""

    admission = GenericHostCapacityAdmission(
        session_factory=lambda: None,
        host_capacity=8,
        cold_launch_burst=2,
        cold_launch_window_seconds=30,
    )
    session = _CountingSession(active=0, recent=2)

    decision = await admission.evaluate_within(session)

    assert decision.admitted is False
    assert decision.limiting_layer == LIMITING_LAYER_COLD_LAUNCH_RATE
    # The launch-window count must not filter on status: a short-lived failure
    # moves to cleanup_pending/cleaned and would otherwise stop being evidence.
    window_query = next(stmt for stmt in session.statements if "created_at" in stmt)
    assert "status" not in window_query


# --- Pre-admission reuses the authoritative reservation (#3880 requirement 5) ---
#
# A precheck boolean is not a ticket. If the workflow simply told the activity
# "I have not allocated yet", a requeue after a lost slot would be refused by
# the very host lease this run already owns, and a race could create a second
# host. Whether the reservation exists is therefore read from the durable
# ledger, keyed by the run's stable runtime binding.


class _LeaseRowSession:
    def __init__(self, rows: dict[str, object]) -> None:
        self.rows = rows
        self.requested: list[str] = []

    async def get(self, _model, key):
        self.requested.append(key)
        return self.rows.get(key)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


@pytest.mark.asyncio
async def test_an_existing_host_reservation_is_read_from_the_ledger(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from moonmind.omnigent.host_leases import generic_host_lease_ref
    from moonmind.omnigent.runtime_bindings import stable_binding_id
    from moonmind.workflows.temporal.activities import (
        omnigent_session_activities as module,
    )

    lease_ref = generic_host_lease_ref(
        runtime_binding_id=stable_binding_id(
            execution_plan_ref="omnigent-execution-plan:sha256:" + "1" * 64,
            idempotency_key="idem-1",
        ),
        host_class_ref="omnigent-opencode@1",
    )
    session = _LeaseRowSession({lease_ref: SimpleNamespace(status="ready")})
    monkeypatch.setattr(
        "api_service.db.base.async_session_maker", lambda: session, raising=False
    )

    held = await module._run_already_holds_generic_host(
        {
            "executionPlanRef": "omnigent-execution-plan:sha256:" + "1" * 64,
            "idempotencyKey": "idem-1",
            "hostClassRef": "omnigent-opencode@1",
            # The workflow's own view is deliberately wrong; the ledger wins.
            "alreadyAllocated": False,
        }
    )

    assert held is True
    assert session.requested == [lease_ref]


@pytest.mark.parametrize("status", ["cleaned", "failed"])
@pytest.mark.asyncio
async def test_a_finished_reservation_is_not_reused(
    monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    """A finished lease freed its slot; reusing it would oversubscribe the host."""

    from types import SimpleNamespace

    from moonmind.omnigent.host_leases import generic_host_lease_ref
    from moonmind.omnigent.runtime_bindings import stable_binding_id
    from moonmind.workflows.temporal.activities import (
        omnigent_session_activities as module,
    )

    plan_ref = "omnigent-execution-plan:sha256:" + "2" * 64
    lease_ref = generic_host_lease_ref(
        runtime_binding_id=stable_binding_id(
            execution_plan_ref=plan_ref, idempotency_key="idem-2"
        ),
        host_class_ref="omnigent-opencode@1",
    )
    session = _LeaseRowSession({lease_ref: SimpleNamespace(status=status)})
    monkeypatch.setattr(
        "api_service.db.base.async_session_maker", lambda: session, raising=False
    )

    held = await module._run_already_holds_generic_host(
        {
            "executionPlanRef": plan_ref,
            "idempotencyKey": "idem-2",
            "hostClassRef": "omnigent-opencode@1",
            "alreadyAllocated": True,
        }
    )

    assert held is False


@pytest.mark.asyncio
async def test_a_caller_without_a_binding_cannot_claim_a_reservation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A caller assertion is not evidence of a reservation.

    The shortcut must be derived from the exact persisted owner. A payload
    that cannot name its binding has no lease to reuse, so its own
    ``alreadyAllocated`` flag must not let it bypass the host count.
    """

    from moonmind.workflows.temporal.activities import (
        omnigent_session_activities as module,
    )

    session = _LeaseRowSession({})
    monkeypatch.setattr(
        "api_service.db.base.async_session_maker", lambda: session, raising=False
    )

    assert (
        await module._run_already_holds_generic_host({"alreadyAllocated": True})
        is False
    )
    assert (
        await module._run_already_holds_generic_host({"alreadyAllocated": False})
        is False
    )
    assert session.requested == []


# --- Conservative fresh-install default (MoonLadderStudios/MoonMind#4458) ---
#
# Plan A defaults fresh installations to one agent host. Omitted, empty, and
# whitespace-only values resolve to 1 through the runtime settings parser;
# every explicit positive value, including 8 or 16, round-trips unchanged.
# Lowering the configured count waits new work without evicting owners, and
# agent hosts never consume the separate container-job count.


def test_missing_empty_and_whitespace_resolve_to_single_host() -> None:
    assert generic_host_capacity(env={}) == 1
    assert generic_host_capacity(env={OMNIGENT_GENERIC_HOST_CAPACITY_ENV: ""}) == 1
    assert generic_host_capacity(env={OMNIGENT_GENERIC_HOST_CAPACITY_ENV: "   "}) == 1
    assert OMNIGENT_GENERIC_HOST_DEFAULT_CAPACITY == 1


@pytest.mark.parametrize("raw", ["1", "2", "8", "16"])
def test_explicit_positive_values_round_trip_unchanged(raw: str) -> None:
    assert generic_host_capacity(env={OMNIGENT_GENERIC_HOST_CAPACITY_ENV: raw}) == int(
        raw
    )


def test_single_host_waits_then_proceeds_after_release() -> None:
    """A second new host waits while one agent holds the single slot."""

    waiting = _decision(active_hosts=1, host_capacity=1)

    assert waiting.admitted is False
    assert waiting.limiting_layer == LIMITING_LAYER_HOST_CAPACITY
    assert _decision(active_hosts=0, host_capacity=1).admitted is True


@pytest.mark.asyncio
async def test_lowered_ceiling_preserves_already_allocated_work() -> None:
    """A lower configured count waits new work; it never evicts owners."""

    factory, _ = _session_factory([1, 0])
    admission = GenericHostCapacityAdmission(
        session_factory=factory,
        host_capacity=1,
        cold_launch_burst=2,
        cold_launch_window_seconds=30,
    )

    waiting = await admission.evaluate()

    assert waiting.admitted is False
    assert waiting.limiting_layer == LIMITING_LAYER_HOST_CAPACITY

    factory, _ = _session_factory([1, 0])
    retaining = GenericHostCapacityAdmission(
        session_factory=factory,
        host_capacity=1,
        cold_launch_burst=2,
        cold_launch_window_seconds=30,
    )

    owned = await retaining.evaluate(already_allocated=True)

    assert owned.admitted is True
    assert owned.limiting_layer is None


@pytest_asyncio.fixture()
async def lease_session_factory(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/host_capacity.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    yield maker
    await engine.dispose()


async def _add_host_lease(
    session_factory,
    *,
    lease_id: str,
    status: str,
    expires_at,
) -> None:
    async with session_factory() as session:
        session.add(
            OmnigentHostBindingRecordV2(
                binding_id=f"binding-{lease_id}",
                host_class_ref="omnigent-opencode@1",
                launch_policy_ref="omnigent-on-demand@5",
                harness_id="opencode-native",
                harness_implementation_ref="harness-impl",
                provider_profile_refs_json=[],
            )
        )
        session.add(
            OmnigentHostLeaseRecordV2(
                lease_id=lease_id,
                binding_id=f"binding-{lease_id}",
                host_class_ref="omnigent-opencode@1",
                runtime_binding_id=f"runtime-binding-{lease_id}",
                generation=1,
                host_lease_generation=1,
                status=status,
                heartbeat_at=datetime.now(UTC),
                expires_at=expires_at,
            )
        )
        await session.commit()


@pytest.mark.asyncio
async def test_expired_host_lease_does_not_spend_host_capacity(
    lease_session_factory,
) -> None:
    """An abandoned host must stop consuming a slot once its lease expires.

    Counting only ``status`` let a host whose execution died without releasing
    its lease keep every queued omnigent run in ``awaiting_slot`` forever: the
    generic host layer reported itself full against a container nothing was
    driving. ``list_recoverable`` already treats ``expires_at`` as reclaimable,
    so capacity accounting has to agree with it or a single dead host wedges the
    whole runtime.
    """

    now = datetime.now(UTC)
    await _add_host_lease(
        lease_session_factory,
        lease_id="abandoned",
        status="ready",
        expires_at=now - timedelta(minutes=5),
    )
    admission = GenericHostCapacityAdmission(
        session_factory=lease_session_factory,
        host_capacity=1,
        cold_launch_burst=8,
        cold_launch_window_seconds=30,
    )

    decision = await admission.evaluate()

    assert decision.active_hosts == 0
    assert decision.admitted is True


@pytest.mark.asyncio
async def test_live_host_lease_still_spends_host_capacity(
    lease_session_factory,
) -> None:
    """Honouring expiry must not hand a second host to a running execution.

    The realizer renews ``expires_at`` on every heartbeat, so a host that is
    still being driven always carries a future expiry.
    """

    await _add_host_lease(
        lease_session_factory,
        lease_id="live",
        status="ready",
        expires_at=datetime.now(UTC) + timedelta(minutes=15),
    )
    admission = GenericHostCapacityAdmission(
        session_factory=lease_session_factory,
        host_capacity=1,
        cold_launch_burst=8,
        cold_launch_window_seconds=30,
    )

    decision = await admission.evaluate()

    assert decision.active_hosts == 1
    assert decision.admitted is False
    assert decision.limiting_layer == LIMITING_LAYER_HOST_CAPACITY


@pytest.mark.asyncio
async def test_expired_cleanup_pending_lease_still_spends_host_capacity(
    lease_session_factory,
) -> None:
    """Teardown that is owed but unconfirmed still occupies the machine.

    ``cleanup_pending`` means cleanup was claimed and has not been confirmed,
    so the container may still be running. Expiry releases the *owner's*
    authority, not the host itself; only ``cleaned`` proves it is gone.
    """

    await _add_host_lease(
        lease_session_factory,
        lease_id="draining",
        status="cleanup_pending",
        expires_at=datetime.now(UTC) - timedelta(minutes=5),
    )
    admission = GenericHostCapacityAdmission(
        session_factory=lease_session_factory,
        host_capacity=1,
        cold_launch_burst=8,
        cold_launch_window_seconds=30,
    )

    decision = await admission.evaluate()

    assert decision.active_hosts == 1
    assert decision.admitted is False


@pytest.mark.asyncio
async def test_host_lease_without_an_expiry_still_spends_host_capacity(
    lease_session_factory,
) -> None:
    """An unknown expiry is not evidence of a free slot; it stays counted."""

    await _add_host_lease(
        lease_session_factory,
        lease_id="undated",
        status="ready",
        expires_at=None,
    )
    admission = GenericHostCapacityAdmission(
        session_factory=lease_session_factory,
        host_capacity=1,
        cold_launch_burst=8,
        cold_launch_window_seconds=30,
    )

    decision = await admission.evaluate()

    assert decision.active_hosts == 1
    assert decision.admitted is False


def test_full_agent_host_does_not_consume_container_job_slot() -> None:
    """Agent hosts and subordinate test jobs use separate counts."""

    from moonmind.config.container_backend_settings import (
        resolve_container_backend_settings,
    )

    assert _decision(active_hosts=1, host_capacity=1).admitted is False
    assert resolve_container_backend_settings({}).max_active_jobs == 1
    assert (
        OMNIGENT_GENERIC_HOST_CAPACITY_ENV
        != "MOONMIND_CONTAINER_BACKEND_MAX_ACTIVE_JOBS"
    )


@pytest.mark.asyncio
async def test_from_environment_honors_live_settings_override_and_reset(
    lease_session_factory,
) -> None:
    """Raising or resetting the aggregate host limit in Settings takes effect live."""

    from api_service.db.models import SettingsOverride
    from api_service.services.settings_catalog import SettingsCatalogService
    from moonmind.omnigent.settings import OMNIGENT_GENERIC_HOST_CAPACITY_SETTING_KEY

    await _add_host_lease(
        lease_session_factory,
        lease_id="active-codex",
        status="ready",
        expires_at=datetime.now(UTC) + timedelta(minutes=15),
    )

    admission = GenericHostCapacityAdmission.from_environment(
        session_factory=lease_session_factory,
        env={OMNIGENT_GENERIC_HOST_CAPACITY_ENV: "1"},
    )

    # Baseline env=1 blocks a second host.
    blocked = await admission.evaluate()
    assert blocked.admitted is False
    assert blocked.host_capacity == 1
    assert blocked.limiting_layer == LIMITING_LAYER_HOST_CAPACITY

    # Saving an instance override in Settings raises live capacity for both
    # advisory evaluate() and transactional evaluate_within() without recreating
    # the admission instance or restarting workers.
    async with lease_session_factory() as session:
        service = SettingsCatalogService(
            env={OMNIGENT_GENERIC_HOST_CAPACITY_ENV: "1"},
            session=session,
        )
        await service.apply_overrides(
            changes={OMNIGENT_GENERIC_HOST_CAPACITY_SETTING_KEY: 2},
            expected_versions={OMNIGENT_GENERIC_HOST_CAPACITY_SETTING_KEY: 1},
        )

    admitted = await admission.evaluate()
    assert admitted.admitted is True
    assert admitted.active_hosts == 1
    assert admitted.host_capacity == 2

    async with lease_session_factory() as session:
        tx_decision = await admission.evaluate_within(session)
    assert tx_decision.admitted is True
    assert tx_decision.host_capacity == 2

    # Non-instance predecessor scoped rows are ignored; only scope=None governs.
    async with lease_session_factory() as session:
        service = SettingsCatalogService(
            env={OMNIGENT_GENERIC_HOST_CAPACITY_ENV: "1"},
            session=session,
        )
        await service.reset_override(OMNIGENT_GENERIC_HOST_CAPACITY_SETTING_KEY)
        session.add(
            SettingsOverride(
                scope="user",
                key=OMNIGENT_GENERIC_HOST_CAPACITY_SETTING_KEY,
                value_json=8,
                is_reset=False,
            )
        )
        await session.commit()

    after_reset = await admission.evaluate()
    assert after_reset.admitted is False
    assert after_reset.host_capacity == 1
    assert after_reset.limiting_layer == LIMITING_LAYER_HOST_CAPACITY

    # Corrupt out-of-range DB override conservatively falls back to env baseline.
    async with lease_session_factory() as session:
        from sqlalchemy import update

        await session.execute(
            update(SettingsOverride)
            .where(
                SettingsOverride.scope.is_(None),
                SettingsOverride.key == OMNIGENT_GENERIC_HOST_CAPACITY_SETTING_KEY,
            )
            .values(value_json=0, is_reset=False)
        )
        await session.commit()

    corrupt_fallback = await admission.evaluate()
    assert corrupt_fallback.admitted is False
    assert corrupt_fallback.host_capacity == 1

@pytest.mark.asyncio
async def test_storage_gate_defers_fresh_hosts_but_not_existing_lease():
    evidence = {"critical": True, "hostFreeBytes": 0, "workspaceFreeBytes": 200 << 30}
    factory, _ = _session_factory([0, 0, 0, 0, 0, 0])
    admission = GenericHostCapacityAdmission(
        session_factory=factory, host_capacity=8, cold_launch_burst=2,
        cold_launch_window_seconds=30, storage_pressure_checker=lambda: evidence.copy(),
    )
    blocked = await admission.evaluate()
    assert not blocked.admitted and blocked.limiting_layer == "storage_pressure"
    assert blocked.storage_pressure == evidence
    assert (await admission.evaluate(already_allocated=True)).admitted
    evidence["critical"] = False
    assert (await admission.evaluate()).admitted
