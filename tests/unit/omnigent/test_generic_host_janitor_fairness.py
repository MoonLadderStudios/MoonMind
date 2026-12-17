"""Generic host janitor passes share their time and reads across the backlog.

MoonLadderStudios/MoonMind#5732: rows whose checks never finish used the whole
pass, every pass, so later bindings, lease-only work and bridge rows were never
reached. These tests run consecutive passes over the database stores, each with
a new janitor, the way scheduled passes run in production.
"""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import event, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from api_service.db.models import (
    Base,
    OmnigentBridgeSession,
    OmnigentExecutionPlanRecord,
    OmnigentHostBindingRecordV2,
    OmnigentHostLeaseRecordV2,
    OmnigentRuntimeBindingRecord,
)
from moonmind.omnigent import generic_host_janitor
from moonmind.omnigent.bridge_store import OmnigentBridgeSessionStore
from moonmind.omnigent.generic_host_janitor import GenericOmnigentHostJanitor
from moonmind.omnigent.host_leases import (
    DbOmnigentHostLeaseRepository,
    generic_host_lease_ref,
)
from moonmind.omnigent.runtime_bindings import (
    DbRuntimeBindingStore,
    RuntimeBindingState,
    create_stable_runtime_binding,
    evolve_binding,
)

# The production 120 s and 150 s in the same proportion: one blocked check
# leaves too little of the pass for a second one.
BINDING_BUDGET = 0.4
PASS_BUDGET = 0.5

PLAN_REF = "omnigent-execution-plan:sha256:" + "1" * 64
HOST_CLASS = "omnigent-opencode@1"
LONG_AGO = datetime(2026, 1, 1, tzinfo=UTC)


async def _never():
    await asyncio.Event().wait()


class Backlog:
    """A stale backlog in the database, and what janitor passes did to it."""

    def __init__(self, sessions):
        self.sessions = sessions
        self.bindings = DbRuntimeBindingStore(sessions)
        self.leases = DbOmnigentHostLeaseRepository(sessions)
        self.bridge = OmnigentBridgeSessionStore(sessions)
        self.owner_checks: list[str] = []
        self.reconciled: list[str] = []
        # What checking one binding's owner, recovering it, or checking one
        # bridge row's closure does. The default is an owner that has closed.
        self.owners = {}
        self.recoveries = {}
        self.closures = {}

    # --- seeding ---------------------------------------------------------

    @staticmethod
    def _binding(name, *, cleaned=False):
        initial = binding = create_stable_runtime_binding(
            execution_plan_ref=PLAN_REF,
            idempotency_key=name,
            provider_leases={},
            initial_phase_results={
                "owner": {
                    "namespace": "default",
                    "workflowId": f"workflow-{name}",
                    "runId": f"run-{name}",
                }
            },
        )
        for state in ("cleanup_pending", "cleaned") if cleaned else ():
            binding = evolve_binding(
                binding,
                expected_revision=binding.revision,
                expected_fencing_generation=1,
                state=RuntimeBindingState(state),
            )
        return OmnigentRuntimeBindingRecord(
            runtime_binding_ref=initial.latestSnapshotRef,
            binding_id=binding.bindingId,
            latest_snapshot_ref=binding.latestSnapshotRef,
            execution_plan_ref=PLAN_REF,
            revision=binding.revision,
            fencing_generation=1,
            state=binding.state.value,
            heartbeat_at=binding.heartbeatAt,
            provider_leases_json={},
            credential_runtime_handles_json={},
            attestation_refs_json={},
            cleanup_authority_refs_json=[],
            phase_results_json=binding.phaseResults,
        )

    @staticmethod
    def _lease(binding_id, *, status="ready"):
        return OmnigentHostLeaseRecordV2(
            lease_id=generic_host_lease_ref(
                runtime_binding_id=binding_id, host_class_ref=HOST_CLASS
            ),
            binding_id="omnigent-host-binding:test",
            runtime_binding_id=binding_id,
            host_class_ref=HOST_CLASS,
            status=status,
            heartbeat_at=LONG_AGO,
            expires_at=LONG_AGO,
        )

    async def _add(self, *rows):
        async with self.sessions() as session:
            session.add_all(rows)
            await session.commit()

    async def add_plan(self):
        """Add the execution plan and host binding every other row refers to."""

        await self._add(
            OmnigentExecutionPlanRecord(
                plan_ref=PLAN_REF,
                schema_version="moonmind.omnigent-execution-plan-envelope.v1",
                payload_json={},
                harness_id="opencode-native",
                harness_implementation_ref="impl",
                host_class_ref=HOST_CLASS,
                launch_policy_ref="omnigent-on-demand@1",
                execution_realizer_ref="generic-omnigent-host@1",
            )
        )
        await self._add(
            OmnigentHostBindingRecordV2(
                binding_id="omnigent-host-binding:test",
                host_class_ref=HOST_CLASS,
                launch_policy_ref="omnigent-on-demand@1",
                harness_id="opencode-native",
                harness_implementation_ref="impl",
                execution_plan_ref=PLAN_REF,
                provider_profile_refs_json=[],
            )
        )

    async def add_bindings(self, count, *, name="binding"):
        """Add stale bindings; return their IDs in stored order."""

        rows = [self._binding(f"{name}-{index}") for index in range(count)]
        await self._add(*rows)
        return sorted(row.binding_id for row in rows)

    async def add_lease_only(self, count, *, name="lease"):
        """Add stale leases of cleaned bindings; return those bindings' IDs."""

        bindings = [
            self._binding(f"{name}-{index}", cleaned=True) for index in range(count)
        ]
        leases = [self._lease(binding.binding_id) for binding in bindings]
        await self._add(*bindings)
        await self._add(*leases)
        return [
            lease.runtime_binding_id
            for lease in sorted(leases, key=lambda lease: lease.lease_id)
        ]

    async def add_bridge_rows(self, count, *, name="bridge"):
        """Add stale open rows whose own binding and lease are cleaned."""

        names = [f"{name}-{index:05d}" for index in range(count)]
        bindings = [self._binding(key, cleaned=True) for key in names]
        leases = [self._lease(row.binding_id, status="cleaned") for row in bindings]
        await self._add(*bindings)
        await self._add(
            *leases,
            *(
                OmnigentBridgeSession(
                    bridge_session_id=key,
                    provider="codex",
                    compatibility_profile="test",
                    moonmind_workflow_id=f"workflow-{key}",
                    moonmind_run_id=f"run-{key}",
                    moonmind_agent_run_id=key,
                    idempotency_key=key,
                    omnigent_endpoint_ref="test",
                    host_type="generic",
                    host_lease_ref=lease.lease_id,
                    status="active",
                    terminal_refs={},
                    metadata_={},
                    updated_at=LONG_AGO,
                )
                for key, lease in zip(names, leases, strict=True)
            ),
        )
        return names

    # --- passes ----------------------------------------------------------

    async def _owner_has_closed(self, binding):
        self.owner_checks.append(binding.bindingId)
        check = self.owners.get(binding.bindingId)
        return True if check is None else await check()

    async def _bridge_owner_closure(self, row):
        check = self.closures.get(row.bridge_session_id)
        return "canceled" if check is None else await check()

    async def _reconcile(self, _plan_ref, binding_id):
        recovery = self.recoveries.get(binding_id)
        if recovery is not None:
            await recovery()
        self.reconciled.append(binding_id)
        binding = await self.bindings.get(binding_id)
        for state in ("cleanup_pending", "cleaned"):
            if binding.state is not RuntimeBindingState.cleaned:
                binding = await self.bindings.update(
                    binding_id,
                    expected_revision=binding.revision,
                    expected_fencing_generation=binding.fencingGeneration,
                    state=RuntimeBindingState(state),
                )
        async with self.sessions() as session:
            await session.execute(
                update(OmnigentHostLeaseRecordV2)
                .where(OmnigentHostLeaseRecordV2.runtime_binding_id == binding_id)
                .values(status="cleaned")
            )
            await session.commit()

    async def run_pass(
        self,
        resume=None,
        *,
        pass_budget=PASS_BUDGET,
        binding_budget=BINDING_BUDGET,
        read_budget=None,
    ):
        # A new janitor each time: only the returned position outlives a pass,
        # in the JSON form a workflow result takes.
        summary = await GenericOmnigentHostJanitor(
            host_leases=self.leases,
            runtime_bindings=self.bindings,
            realizer=SimpleNamespace(reconcile=self._reconcile),
            stale_after_seconds=0,
            owner_has_closed=self._owner_has_closed,
            binding_budget_seconds=binding_budget,
            pass_budget_seconds=pass_budget,
            # A pass given longer on a busy machine gives its reads longer too.
            read_budget_seconds=pass_budget if read_budget is None else read_budget,
            bridge_sessions=self.bridge,
            bridge_owner_closure=self._bridge_owner_closure,
        ).run(resume=resume)
        return json.loads(json.dumps(summary))

    async def bridge_status(self, bridge_session_id):
        return (await self.bridge.get_bridge_session(bridge_session_id)).status


@pytest_asyncio.fixture
async def backlog(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/janitor.db")
    async with engine.begin() as connection:
        await connection.run_sync(
            lambda connection: Base.metadata.create_all(
                connection,
                tables=[
                    OmnigentBridgeSession.__table__,
                    OmnigentExecutionPlanRecord.__table__,
                    OmnigentHostBindingRecordV2.__table__,
                    OmnigentHostLeaseRecordV2.__table__,
                    OmnigentRuntimeBindingRecord.__table__,
                ],
            )
        )
    seeded = Backlog(async_sessionmaker(engine, expire_on_commit=False))
    await seeded.add_plan()
    yield seeded
    await engine.dispose()


async def _slow_and_unverified():
    await asyncio.sleep(BINDING_BUDGET * 0.8)
    return None


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked_by", ["stalled", "unverified", "save"])
async def test_rows_behind_permanently_blocked_ones_are_reached(backlog, blocked_by):
    """Two blocked rows lead every kind and never clear.

    Each kind leads at least every third pass and then finishes at least one
    row, so a row with two ahead of it waits at most nine passes.
    """

    *blocked, eligible = await backlog.add_bindings(3)
    *blocked_leases, eligible_lease = await backlog.add_lease_only(3)
    *blocked_rows, eligible_row = await backlog.add_bridge_rows(3)
    check = _slow_and_unverified if blocked_by == "unverified" else _never
    backlog.closures = dict.fromkeys(blocked_rows, check)
    if blocked_by == "save":
        backlog.recoveries = dict.fromkeys([*blocked, *blocked_leases], _never)
    else:
        backlog.owners = dict.fromkeys([*blocked, *blocked_leases], check)
    before = [await backlog.bindings.get(binding_id) for binding_id in blocked]

    resume = None
    for _ in range(9):
        resume = (await backlog.run_pass(resume))["resume"]
        hosts_done = {eligible, eligible_lease} <= set(backlog.reconciled)
        if hosts_done and await backlog.bridge_status(eligible_row) == "canceled":
            break
    else:
        pytest.fail(f"unreached rows after 9 passes: {backlog.reconciled}")

    assert sorted(backlog.reconciled) == sorted([eligible, eligible_lease])
    # An expired or unverified check never becomes authority to clean up.
    for row in blocked_rows:
        assert await backlog.bridge_status(row) == "active"
    after = [await backlog.bindings.get(binding_id) for binding_id in blocked]
    if blocked_by == "save":
        # The unfinished save stays recoverable.
        assert [binding.state for binding in after] == [b.state for b in before]
    else:
        assert after == before


@pytest.mark.asyncio
async def test_row_cut_short_by_the_pass_gets_a_full_allowance_next(backlog):
    """A slow but healthy recovery must not always follow a blocked one."""

    blocked, slow = await backlog.add_bindings(2)
    backlog.owners = {blocked: _never}

    async def slow_save():
        # Fits one allowance, but not what a blocked row leaves of the pass.
        await asyncio.sleep(0.4)

    backlog.recoveries = {slow: slow_save}
    budgets = {"binding_budget": 0.6, "pass_budget": 0.9}

    first = await backlog.run_pass(**budgets)
    assert backlog.owner_checks == [blocked, slow]
    assert backlog.reconciled == []

    await backlog.run_pass(first["resume"], **budgets)
    assert backlog.owner_checks == [blocked, slow, slow, blocked]
    assert backlog.reconciled == [slow]


@pytest.mark.asyncio
async def test_open_owners_are_untouched_however_often_they_are_checked(backlog):
    async def still_open():
        return False

    async def no_closure():
        return None

    [binding] = await backlog.add_bindings(1)
    [leased] = await backlog.add_lease_only(1)
    [row] = await backlog.add_bridge_rows(1)
    backlog.owners = {binding: still_open, leased: still_open}
    backlog.closures = {row: no_closure}
    before = [await backlog.bindings.get(key) for key in (binding, leased)]

    resume = None
    for _ in range(3):
        summary = await backlog.run_pass(resume)
        resume = summary["resume"]
        assert (summary["conflicts"], summary["reconciled"]) == (2, 0)

    assert backlog.owner_checks == [binding, leased] * 3
    assert backlog.reconciled == []
    assert [await backlog.bindings.get(key) for key in (binding, leased)] == before
    assert await backlog.bridge_status(row) == "active"


@pytest.mark.asyncio
async def test_pass_lost_before_it_reports_is_repeated_from_its_start(backlog):
    """A worker that dies mid-pass leaves the previous position in force."""

    first, second = await backlog.add_bindings(2)
    entered = asyncio.Event()

    async def interrupted():
        entered.set()
        await _never()

    backlog.recoveries = {second: interrupted}
    lost = asyncio.create_task(backlog.run_pass(pass_budget=30))
    await asyncio.wait_for(entered.wait(), timeout=10)
    lost.cancel()
    with pytest.raises(asyncio.CancelledError):
        await lost

    backlog.recoveries = {}
    summary = await backlog.run_pass(None, pass_budget=30)

    # The finished row is gone and the interrupted one is recovered once.
    assert backlog.reconciled == [first, second]
    assert summary["runtimeBindingsExamined"] == 1
    assert summary["failures"] == []


@pytest.mark.asyncio
async def test_lease_of_an_unread_binding_is_left_to_that_binding(backlog, monkeypatch):
    """A bounded page must not turn a waiting binding into lease-only work."""

    monkeypatch.setattr(generic_host_janitor, "_PAGE_ROWS", 1)
    read, waiting = await backlog.add_bindings(2)
    await backlog._add(backlog._lease(waiting))

    async def still_open():
        return False

    backlog.owners = dict.fromkeys([read, waiting], still_open)

    first = await backlog.run_pass(pass_budget=30)
    assert first["hostLeasesExamined"] == 1
    assert backlog.owner_checks == [read]
    await backlog.run_pass(first["resume"], pass_budget=30)
    assert backlog.owner_checks == [read, waiting]


@pytest.mark.asyncio
@pytest.mark.parametrize("lead", ["runtimeBindings", "hostLeases"])
async def test_unreadable_bindings_are_still_recovered_through_their_leases(
    backlog, lead
):
    """One corrupt row fails the whole binding read; hosts must still be freed."""

    corrupt, healthy = await backlog.add_bindings(2)
    await backlog._add(backlog._lease(healthy))
    async with backlog.sessions() as session:
        await session.execute(
            update(OmnigentRuntimeBindingRecord)
            .where(OmnigentRuntimeBindingRecord.binding_id == corrupt)
            .values(latest_snapshot_ref="invalid")
        )
        await session.commit()

    summary = await backlog.run_pass({"lead": lead}, pass_budget=30)

    assert [failure["stage"] for failure in summary["failures"]] == ["runtimeBindings"]
    assert backlog.reconciled == [healthy]


@pytest.mark.asyncio
@pytest.mark.parametrize("stalled", ["runtimeBindings", "hostLeases", "bridgeSessions"])
async def test_stalled_read_leaves_the_other_kinds_their_turn(
    backlog, monkeypatch, stalled
):
    """One store that never answers must not use up the pass for the others."""

    [binding] = await backlog.add_bindings(1)
    [leased] = await backlog.add_lease_only(1)
    [row] = await backlog.add_bridge_rows(1)

    async def never(**_page):
        await _never()

    repository, read = {
        "runtimeBindings": (backlog.bindings, "list_recoverable"),
        "hostLeases": (backlog.leases, "list_recoverable"),
        "bridgeSessions": (backlog.bridge, "list_stale_open_generic_sessions"),
    }[stalled]
    monkeypatch.setattr(repository, read, never)

    summary = await backlog.run_pass(
        {"lead": stalled, stalled: "last-finished"}, pass_budget=5, read_budget=1
    )

    assert summary["failures"] == [{"stage": stalled, "reason": "TimeoutError"}]
    reached = {
        "runtimeBindings": binding in backlog.reconciled,
        "hostLeases": leased in backlog.reconciled,
        "bridgeSessions": await backlog.bridge_status(row) == "canceled",
    }
    assert reached == {stage: stage != stalled for stage in reached}
    # The kind that could not be read resumes where it was.
    assert summary["resume"][stalled] == "last-finished"


@pytest.mark.asyncio
async def test_unusable_position_starts_from_the_front(backlog):
    [binding] = await backlog.add_bindings(1)

    summary = await backlog.run_pass(
        {"lead": "retiredStage", "runtimeBindings": None, "other": 1}, pass_budget=30
    )

    assert backlog.reconciled == [binding]
    assert summary["resume"] == {
        "lead": "runtimeBindings",
        "runtimeBindings": binding,
        "hostLeases": "",
        "bridgeSessions": "",
    }


@pytest.mark.asyncio
async def test_pass_reads_stay_bounded_on_a_large_backlog(backlog):
    """Reads per pass do not grow with the backlog, and still cover all of it."""

    size, page = 1500, 100
    bindings = await backlog.add_bindings(size)
    leased = await backlog.add_lease_only(size)
    rows = await backlog.add_bridge_rows(size)

    async def still_open():
        return False

    closure_checks = []

    async def no_closure(row):
        closure_checks.append(row.bridge_session_id)

    backlog.owners = dict.fromkeys([*bindings, *leased], still_open)
    backlog._bridge_owner_closure = no_closure
    loaded: Counter[str] = Counter()

    def count(target, _context):
        loaded[type(target).__name__] += 1

    models = (
        OmnigentBridgeSession,
        OmnigentHostLeaseRecordV2,
        OmnigentRuntimeBindingRecord,
    )
    for model in models:
        event.listen(model, "load", count)
    try:
        summary = await backlog.run_pass(pass_budget=60)
        first_pass = dict(loaded)
        for _ in range(size // page - 1):
            summary = await backlog.run_pass(summary["resume"], pass_budget=60)
    finally:
        for model in models:
            event.remove(model, "load", count)

    assert first_pass == {
        "OmnigentBridgeSession": page,
        "OmnigentHostLeaseRecordV2": page,
        # One page, and the one binding behind each lease-only row.
        "OmnigentRuntimeBindingRecord": 2 * page,
    }
    assert sorted(backlog.owner_checks) == sorted([*bindings, *leased])
    assert sorted(closure_checks) == rows
    # Credential maintenance must still see every host that mounts a home.
    everything = await backlog.bindings.list_recoverable(
        stale_before=datetime.now(UTC) + timedelta(days=1)
    )
    assert sorted(binding.bindingId for binding in everything) == bindings
