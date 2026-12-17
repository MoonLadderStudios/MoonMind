"""Generic host janitor: per-binding budgets and visible failures.

MoonLadderStudios/MoonMind#5493: one slow binding cannot starve the rest of a
pass, a failed reconcile logs its original exception and leaves its code on the
binding, and a degraded pass is distinguishable from a clean one.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from moonmind.omnigent.control_plane import metrics as control_plane_metrics
from moonmind.omnigent.generic_host_janitor import GenericOmnigentHostJanitor
from moonmind.omnigent.harness_platform.failures import HarnessPlatformError
from moonmind.omnigent.runtime_bindings import (
    InMemoryStableRuntimeBindingStore,
    RuntimeBindingState,
    record_cleanup_failure,
)
from moonmind.omnigent.session_deletion import SessionDeletionRefused

_JANITOR_LOGGER = "moonmind.omnigent.generic_host_janitor"


class _NoLeases:
    async def list_recoverable(self, *, stale_before, **_page):
        return ()


async def _closed_owner(_binding):
    return True


class _AbandonedBindings(InMemoryStableRuntimeBindingStore):
    """Serve the created bindings, in order, as the stale inventory."""

    def __init__(self) -> None:
        super().__init__()
        self.abandoned: tuple = ()

    async def list_recoverable(self, *, stale_before, **_page):
        return self.abandoned


async def _abandoned(store, *names):
    store.abandoned = tuple(
        [
            await store.create_initial(
                execution_plan_ref="omnigent-execution-plan:sha256:"
                + format(index, "x") * 64,
                idempotency_key=name,
                provider_leases={},
            )
            for index, name in enumerate(names, start=1)
        ]
    )
    return store.abandoned


@pytest.mark.asyncio
async def test_slow_binding_does_not_starve_the_rest_of_the_pass(caplog):
    store = _AbandonedBindings()
    slow, first, second = await _abandoned(store, "slow", "first", "second")
    reconciled: list[str] = []

    async def reconcile(_plan_ref, binding_id):
        if binding_id == slow.bindingId:
            # A workspace save that cannot finish within the binding's budget.
            await asyncio.Event().wait()
        reconciled.append(binding_id)

    janitor = GenericOmnigentHostJanitor(
        host_leases=_NoLeases(),
        runtime_bindings=store,
        realizer=SimpleNamespace(reconcile=reconcile),
        owner_has_closed=_closed_owner,
        binding_budget_seconds=0.05,
    )
    with caplog.at_level("WARNING", logger=_JANITOR_LOGGER):
        summary = await janitor.run()

    assert reconciled == [first.bindingId, second.bindingId]
    assert summary["reconciled"] == 2
    assert summary["failures"] == [
        {"runtimeBindingId": slow.bindingId, "reason": "TimeoutError"}
    ]
    assert (await store.get(slow.bindingId)).failureCode == "TimeoutError"
    [record] = [r for r in caplog.records if slow.bindingId in r.getMessage()]
    assert isinstance(record.exc_info[1], TimeoutError)


@pytest.mark.asyncio
async def test_pass_budget_defers_unreached_bindings_without_failing_them():
    store = _AbandonedBindings()
    slow, unreached = await _abandoned(store, "slow", "unreached")

    async def reconcile(_plan_ref, _binding_id):
        await asyncio.Event().wait()

    summary = await GenericOmnigentHostJanitor(
        host_leases=_NoLeases(),
        runtime_bindings=store,
        realizer=SimpleNamespace(reconcile=reconcile),
        owner_has_closed=_closed_owner,
        binding_budget_seconds=5,
        pass_budget_seconds=0.05,
    ).run()

    assert summary["failures"] == [
        {"runtimeBindingId": slow.bindingId, "reason": "TimeoutError"}
    ]
    assert summary["deferred"] == 1
    assert await store.get(unreached.bindingId) == unreached


@pytest.mark.asyncio
async def test_failed_reconcile_logs_the_original_exception_and_records_its_code(
    caplog,
):
    store = _AbandonedBindings()
    failing, unchecked = await _abandoned(store, "failing", "unchecked")
    removal_error = HarnessPlatformError(
        "docker rm timed out", code="OMNIGENT_HOST_CLEANUP_FAILED"
    )
    owner_error = RuntimeError("temporal unavailable")

    async def owner_has_closed(binding):
        if binding.bindingId == unchecked.bindingId:
            raise owner_error
        return True

    async def reconcile(_plan_ref, _binding_id):
        raise removal_error

    with caplog.at_level("WARNING", logger=_JANITOR_LOGGER):
        summary = await GenericOmnigentHostJanitor(
            host_leases=_NoLeases(),
            runtime_bindings=store,
            realizer=SimpleNamespace(reconcile=reconcile),
            owner_has_closed=owner_has_closed,
        ).run()

    assert summary["failures"] == [
        {
            "runtimeBindingId": failing.bindingId,
            "reason": "OMNIGENT_HOST_CLEANUP_FAILED",
        },
        {"runtimeBindingId": unchecked.bindingId, "reason": "RuntimeError"},
    ]
    assert (
        await store.get(failing.bindingId)
    ).failureCode == "OMNIGENT_HOST_CLEANUP_FAILED"
    # An owner that could not be checked may still be live: leave its binding.
    assert await store.get(unchecked.bindingId) == unchecked
    logged = [record.exc_info[1] for record in caplog.records if record.exc_info]
    assert any(exc is removal_error for exc in logged)
    assert any(exc is owner_error for exc in logged)


class _StalledFailureWrites(_AbandonedBindings):
    """A binding store that never answers a failure-code write."""

    async def update(self, binding_id, **kwargs):
        if "failureCode" in (kwargs.get("updates") or {}):
            await asyncio.Event().wait()
        return await super().update(binding_id, **kwargs)


@pytest.mark.asyncio
async def test_stalled_failure_recording_does_not_hold_up_the_pass(caplog):
    store = _StalledFailureWrites()
    failing, following = await _abandoned(store, "failing", "following")
    reconciled: list[str] = []

    async def reconcile(_plan_ref, binding_id):
        if binding_id == failing.bindingId:
            raise HarnessPlatformError(
                "docker rm timed out", code="OMNIGENT_HOST_CLEANUP_FAILED"
            )
        reconciled.append(binding_id)

    janitor = GenericOmnigentHostJanitor(
        host_leases=_NoLeases(),
        runtime_bindings=store,
        realizer=SimpleNamespace(reconcile=reconcile),
        owner_has_closed=_closed_owner,
        failure_record_budget_seconds=0.05,
    )
    with caplog.at_level("WARNING", logger=_JANITOR_LOGGER):
        summary = await asyncio.wait_for(janitor.run(), timeout=5)

    assert reconciled == [following.bindingId]
    assert summary["reconciled"] == 1
    assert summary["failures"] == [
        {
            "runtimeBindingId": failing.bindingId,
            "reason": "OMNIGENT_HOST_CLEANUP_FAILED",
        }
    ]
    assert (await store.get(failing.bindingId)).failureCode is None
    assert any(
        "could not record" in record.getMessage()
        and failing.bindingId in record.getMessage()
        for record in caplog.records
    )


@pytest.mark.asyncio
async def test_stale_attempt_does_not_record_over_a_janitor_owned_binding():
    store = _AbandonedBindings()
    [binding] = await _abandoned(store, "taken-over")
    taken = await store.update(
        binding.bindingId,
        expected_revision=binding.revision,
        expected_fencing_generation=binding.fencingGeneration,
        state=RuntimeBindingState.cleanup_pending,
        increment_fence=True,
    )

    assert (
        await record_cleanup_failure(
            store,
            binding.bindingId,
            "OMNIGENT_HOST_CLEANUP_FAILED",
            fencing_generation=binding.fencingGeneration,
        )
        is None
    )
    assert await store.get(binding.bindingId) == taken

    recorded = await record_cleanup_failure(
        store,
        binding.bindingId,
        "OMNIGENT_HOST_CLEANUP_FAILED",
        fencing_generation=taken.fencingGeneration,
    )
    assert recorded.failureCode == "OMNIGENT_HOST_CLEANUP_FAILED"
    assert recorded.state is RuntimeBindingState.cleanup_pending


@pytest.mark.asyncio
async def test_degraded_generic_pass_is_distinguishable_from_a_clean_pass(
    monkeypatch,
):
    from moonmind.workflows.temporal.activities import omnigent_activities

    async def oauth_pass(_request):
        return {"status": "completed", "actions": [], "count": 0}

    passes = iter(
        (
            {"examined": 1, "reconciled": 1, "conflicts": 0, "failures": []},
            {
                "examined": 1,
                "reconciled": 0,
                "conflicts": 0,
                "failures": [{"runtimeBindingId": "b", "reason": "TimeoutError"}],
            },
        )
    )

    position = {"lead": "hostLeases", "hostLeases": "lease-7"}
    resumed = []

    async def run(_self, *, resume):
        resumed.append(resume)
        return next(passes)

    monkeypatch.setattr(omnigent_activities, "_reconcile_oauth_hosts", oauth_pass)
    monkeypatch.setattr("moonmind.omnigent.settings.generic_host_enabled", lambda: True)
    monkeypatch.setattr(
        "moonmind.omnigent.production.build_generic_omnigent_execution_services",
        lambda **_kwargs: SimpleNamespace(
            host_lease_repository=None,
            runtime_binding_store=None,
            generic_realizer=None,
        ),
    )
    monkeypatch.setattr(GenericOmnigentHostJanitor, "run", run)

    def janitor_outcomes() -> dict[str, int]:
        return {
            labels["janitor_outcome"]: count
            for name, labels, count in control_plane_metrics.counter_series()
            if name == control_plane_metrics.JANITOR_OPERATIONS
        }

    control_plane_metrics.reset()
    try:
        await omnigent_activities.omnigent_oauth_host_janitor_activity({})
        after_clean = janitor_outcomes()
        degraded = await omnigent_activities.omnigent_oauth_host_janitor_activity(
            {"genericHostResume": position}
        )
        after_degraded = janitor_outcomes()
    finally:
        control_plane_metrics.reset()

    assert after_clean == {"success": 1}
    assert after_degraded == {"success": 1, "failure": 1}
    assert degraded["status"] == "degraded"
    # Each pass resumes from the position the workflow hands it.
    assert resumed == [None, position]


@pytest.mark.asyncio
async def test_pass_position_survives_a_pass_that_could_not_run(monkeypatch):
    """MoonLadderStudios/MoonMind#5732: a failed pass must not restart the order."""

    from moonmind.workflows.temporal.activities import omnigent_activities

    async def oauth_pass(_request):
        return {"status": "completed", "actions": [], "count": 0}

    def unavailable(**_kwargs):
        raise ConnectionError("database restarting")

    monkeypatch.setattr(omnigent_activities, "_reconcile_oauth_hosts", oauth_pass)
    monkeypatch.setattr("moonmind.omnigent.settings.generic_host_enabled", lambda: True)
    monkeypatch.setattr(
        "moonmind.omnigent.production.build_generic_omnigent_execution_services",
        unavailable,
    )
    position = {"lead": "hostLeases", "hostLeases": "lease-7"}

    result = await omnigent_activities.omnigent_oauth_host_janitor_activity(
        {"genericHostResume": position}
    )

    assert result["status"] == "degraded"
    assert result["genericHost"] == {
        "failures": [{"reason": "ConnectionError"}],
        "resume": position,
    }


# --- Closed sessions whose host cleanup finished (MoonLadderStudios/MoonMind#5663)
#
# Canonical cleanup completed and the host and credentials are released, but
# the runtime binding never reached ``cleaned``: either the teardown stopped
# before its final write, or its workspace save was deferred. The janitor must
# settle such a binding from exact evidence or report why it cannot, without
# advancing the binding fence on every pass.


async def _closed_session(
    tmp_path, *, completer="generic", record_claim=True, complete=True
):
    """Leave the persisted state the deployment reported for one session."""

    from dataclasses import asdict

    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
    from sqlalchemy.orm import sessionmaker

    from api_service.db.models import Base
    from moonmind.omnigent.control_plane import OmnigentControlPlaneStore
    from moonmind.omnigent.control_plane.cleanup_authority import (
        CanonicalCleanupAuthority,
    )
    from moonmind.omnigent.realizers.generic_host import _GENERIC_HOST_CLEANUP_OWNER
    from moonmind.omnigent.runtime_bindings import stable_binding_id
    from tests.unit.omnigent.test_generic_platform_production_services import (
        _generic_publication_harness,
        _plan,
        _prime_attested_host_binding,
    )

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/canonical.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    canonical = OmnigentControlPlaneStore(
        sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    )
    async with canonical.transaction() as repos:
        await repos.sessions.create(
            session_id="oms_generic",
            moonmind_workflow_id="workflow-1",
            provider="codex",
            provider_session_ref="session-1",
        )
    harness = await _generic_publication_harness({})
    plan = _plan("opencode-go/model")
    await _prime_attested_host_binding(harness, plan)
    authority = CanonicalCleanupAuthority(canonical)
    harness.realizer._cleanup_authority = authority
    harness.canonical = canonical
    harness.engine = engine
    harness.plan = plan

    owner_class = (
        _GENERIC_HOST_CLEANUP_OWNER if completer == "generic" else "session_supervisor"
    )
    claim = await authority.claim("oms_generic", owner_class=owner_class)
    binding_id = stable_binding_id(
        execution_plan_ref=plan.planRef,
        idempotency_key=harness.publish_request.idempotency_key,
    )
    binding = await harness.runtime_store.get(binding_id)
    lease = await harness.host_leases.get(binding.hostLeaseRef)
    lease = await harness.host_leases.claim_cleanup(
        lease.leaseRef, expected_generation=lease.generation
    )
    await harness.host_leases.mark_cleaned(
        lease.leaseRef, expected_generation=lease.generation
    )
    if complete:
        assert await authority.complete(claim)
    phases = {
        **(binding.phaseResults or {}),
        "owner": {"namespace": "default", "workflowId": "workflow-1", "runId": "run-1"},
        "workspace": harness.publish_request.model_dump(
            mode="json", by_alias=True, exclude_none=True
        ),
    }
    if record_claim and completer == "generic":
        phases["cleanupClaim"] = asdict(claim)
    await harness.runtime_store.update(
        binding_id,
        expected_revision=binding.revision,
        expected_fencing_generation=binding.fencingGeneration,
        state=RuntimeBindingState.cleanup_pending,
        updates={"omnigentSessionId": "session-1", "phaseResults": phases},
    )
    harness.binding_id = binding_id
    harness.events.clear()
    harness.realizer._provider_leases.release_from_binding = _record(
        harness, "provider-released"
    )
    return harness


def _record(harness, event):
    async def record(*_args, **_kwargs):
        harness.events.append(event)

    return record


class _Inventory(InMemoryStableRuntimeBindingStore):
    """Serve every binding still awaiting cleanup as the stale inventory."""

    async def list_recoverable(self, *, stale_before, **_page):
        return tuple(
            binding
            for binding in self._bindings.values()
            if binding.state is not RuntimeBindingState.cleaned
        )


def _janitor(harness, *, owner_has_closed=_closed_owner):
    store = _Inventory()
    store._bindings = harness.runtime_store._bindings
    store._finalization_locks = harness.runtime_store._finalization_locks
    harness.realizer._runtime_bindings = store
    harness.runtime_store = store
    return GenericOmnigentHostJanitor(
        host_leases=_NoLeases(),
        runtime_bindings=store,
        realizer=harness.realizer,
        owner_has_closed=owner_has_closed,
    )


async def _defer_save(harness, code="WORKSPACE_SAVE_UNAVAILABLE"):
    """Record the failed save exactly as cleanup leaves it."""

    binding = await harness.runtime_store.get(harness.binding_id)
    retention = {
        "version": "unsaved-v1",
        "availability": "locally_retained_but_unsaved",
        "reasonCode": code,
        "recordedAt": "2026-11-01T00:00:00+00:00",
        "retainUntil": "2026-12-01T00:00:00+00:00",
    }
    await harness.runtime_store.update(
        binding.bindingId,
        expected_revision=binding.revision,
        expected_fencing_generation=binding.fencingGeneration,
        updates={"phaseResults": {**binding.phaseResults, "saveDeferred": retention}},
    )
    return retention


def _failing_save(harness, error):
    async def save(_request):
        harness.events.append("workspace-save-failed")
        raise error

    return save


class _RetainingPublisher:
    """Track the local unsaved-work marker the publisher keeps."""

    def __init__(self, harness):
        self._inner = harness.realizer._workspace_publisher
        self.marked = 0
        self.released = 0
        self.save_request_workspace = self._inner.save_request_workspace

    async def retain_unsaved_request_workspace(self, _request, *, reason_code):
        self.marked += 1
        return {"reasonCode": reason_code}

    async def release_unsaved_request_workspace(self, _request):
        self.released += 1

    def resolve_request_workspace(self, _request, *, must_exist=True):
        from pathlib import Path

        return Path("/work/agent_jobs/temporal_sandbox/workspace-1/repo")


@pytest.mark.asyncio
async def test_restart_after_teardown_settles_without_releasing_again(tmp_path):
    harness = await _closed_session(tmp_path)
    janitor = _janitor(harness)
    before = await harness.runtime_store.get(harness.binding_id)

    summary = await janitor.run()

    after = await harness.runtime_store.get(harness.binding_id)
    assert summary["reconciled"] == 1
    assert summary["conflicts"] == 0
    assert summary["failures"] == []
    assert after.state is RuntimeBindingState.cleaned
    assert after.fencingGeneration == before.fencingGeneration
    assert after.phaseResults["cleanupSettlement"] == {
        "status": "already_completed",
        "sessionId": "oms_generic",
        "generation": before.phaseResults["cleanupClaim"]["generation"],
    }
    # The teardown already removed the host and its credentials; only fenced
    # provider capacity is released, and the save the stop interrupted runs.
    assert "host-cleaned" not in harness.events
    assert "credentials-cleaned" not in harness.events
    assert "session-drained" not in harness.events
    assert harness.events.count("provider-released") == 1
    assert harness.events.count("workspace-saved") == 1
    assert (await janitor.run())["examined"] == 0
    await harness.engine.dispose()


@pytest.mark.asyncio
async def test_completed_cleanup_from_an_earlier_janitor_pass_is_settled(tmp_path):
    """A recovery pass that completed cleanup records no binding claim."""

    harness = await _closed_session(tmp_path, record_claim=False)

    summary = await _janitor(harness).run()

    assert summary["reconciled"] == 1
    after = await harness.runtime_store.get(harness.binding_id)
    assert after.state is RuntimeBindingState.cleaned
    assert "host-cleaned" not in harness.events


@pytest.mark.asyncio
async def test_failed_save_is_retained_and_reported_until_storage_recovers(
    tmp_path,
):
    harness = await _closed_session(tmp_path)
    await _defer_save(harness)
    publisher = _RetainingPublisher(harness)
    harness.realizer._workspace_publisher = publisher
    saver = publisher.save_request_workspace
    publisher.save_request_workspace = _failing_save(
        harness,
        HarnessPlatformError("storage is full", code="WORKSPACE_SAVE_UNAVAILABLE"),
    )
    janitor = _janitor(harness)
    initial = await harness.runtime_store.get(harness.binding_id)

    first = await janitor.run()
    blocked = await harness.runtime_store.get(harness.binding_id)
    second = await janitor.run()
    repeated = await harness.runtime_store.get(harness.binding_id)

    expected_failure = {
        "runtimeBindingId": harness.binding_id,
        "reason": "OMNIGENT_WORKSPACE_SAVE_DEFERRED",
        "cause": "WORKSPACE_SAVE_UNAVAILABLE",
        "recoveryLocation": "/work/agent_jobs/temporal_sandbox/workspace-1/repo",
    }
    assert first["failures"] == [expected_failure]
    assert second["failures"] == [expected_failure]
    assert first["conflicts"] == second["conflicts"] == 0
    # Capacity is released once, the only copy stays where it was, and the
    # retention window is never mistaken for a save.
    assert blocked.state is RuntimeBindingState.cleanup_pending
    assert "saved" not in blocked.phaseResults
    assert blocked.failureCode == "OMNIGENT_WORKSPACE_SAVE_DEFERRED"
    assert harness.events.count("provider-released") == 1
    assert harness.events.count("workspace-save-failed") == 2
    assert publisher.released == 0
    # No fence advance at all, and the repeated blocked pass writes nothing.
    assert blocked.fencingGeneration == initial.fencingGeneration
    assert repeated == blocked

    publisher.save_request_workspace = saver
    recovered = await janitor.run()

    cleaned = await harness.runtime_store.get(harness.binding_id)
    assert recovered["reconciled"] == 1
    assert recovered["failures"] == []
    assert cleaned.state is RuntimeBindingState.cleaned
    assert cleaned.phaseResults["saved"]["archiveRef"] == "artifact://saved"
    assert publisher.released == 1
    assert harness.events.count("provider-released") == 1
    assert "host-cleaned" not in harness.events
    await harness.engine.dispose()


@pytest.mark.asyncio
async def test_live_competing_owner_stays_a_conflict_without_fence_writes(tmp_path):
    """A concurrent newer turn's teardown still holds the live claim."""

    harness = await _closed_session(tmp_path, completer="other", complete=False)
    binding = await harness.runtime_store.get(harness.binding_id)
    janitor = _janitor(harness)

    passes = [await janitor.run() for _ in range(3)]

    assert [summary["conflicts"] for summary in passes] == [1, 1, 1]
    assert all(summary["failures"] == [] for summary in passes)
    # The repeated conflict neither advances the fence nor releases anything.
    assert await harness.runtime_store.get(harness.binding_id) == binding
    assert harness.events == []
    await harness.engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("evidence", ["other_owner", "host_still_held"])
async def test_completed_cleanup_without_exact_evidence_is_an_actionable_block(
    tmp_path, evidence
):
    harness = await _closed_session(
        tmp_path, completer="other" if evidence == "other_owner" else "generic"
    )
    if evidence == "host_still_held":
        # Another binding's teardown, not this one, completed the session.
        binding = await harness.runtime_store.get(harness.binding_id)
        lease = await harness.host_leases.acquire(
            execution_plan_ref=harness.plan.planRef,
            runtime_binding_id="omnigent-runtime-binding:sha256:" + "e" * 64,
            host_class_ref=harness.plan.payload.hostClassRef,
            launch_policy_ref=harness.plan.payload.launchPolicyRef,
            harness_id=harness.plan.payload.harnessId,
            harness_implementation_ref=harness.plan.payload.harnessImplementationRef,
            provider_profile_refs=(harness.acquired.provider_profile_ref,),
        )
        await harness.runtime_store.update(
            binding.bindingId,
            expected_revision=binding.revision,
            expected_fencing_generation=binding.fencingGeneration,
            updates={"hostLeaseRef": lease.leaseRef},
        )
    janitor = _janitor(harness)
    first = await janitor.run()
    blocked = await harness.runtime_store.get(harness.binding_id)
    second = await janitor.run()

    [failure] = first["failures"]
    assert failure["reason"] == "OMNIGENT_CLEANUP_OWNERSHIP_UNVERIFIED"
    assert second["failures"] == first["failures"]
    assert blocked.state is RuntimeBindingState.cleanup_pending
    assert blocked.failureCode == "OMNIGENT_CLEANUP_OWNERSHIP_UNVERIFIED"
    assert await harness.runtime_store.get(harness.binding_id) == blocked
    # Nothing is released on unverified ownership, and no workspace is saved.
    assert harness.events == []
    await harness.engine.dispose()


class _Temporal:
    """Answer exact-run and latest-execution describes like Temporal."""

    def __init__(self, exact, latest=None):
        self.statuses = {"run-1": exact, None: latest or exact}
        self.described: list[tuple[str, str | None]] = []

    async def client(self, _address, _namespace):
        return self

    def get_workflow_handle(self, workflow_id, run_id=None):
        self.described.append((workflow_id, run_id))
        status = self.statuses[run_id]

        async def describe():
            return SimpleNamespace(status=status)

        return SimpleNamespace(describe=describe)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exact", "latest", "closed"),
    [
        ("CANCELED", "CANCELED", True),
        ("FAILED", "FAILED", True),
        ("CONTINUED_AS_NEW", "RUNNING", None),
        ("RUNNING", "RUNNING", False),
    ],
)
async def test_owner_closure_needs_the_exact_closed_run(
    monkeypatch, exact, latest, closed
):
    from temporalio.client import WorkflowExecutionStatus

    from moonmind.omnigent.generic_host_janitor import temporal_owner_has_closed

    temporal = _Temporal(
        WorkflowExecutionStatus[exact], WorkflowExecutionStatus[latest]
    )
    monkeypatch.setattr(
        "moonmind.workflows.temporal.client.get_temporal_client", temporal.client
    )
    owned = SimpleNamespace(
        phaseResults={
            "owner": {"namespace": "default", "workflowId": "wf", "runId": "run-1"}
        }
    )

    assert await temporal_owner_has_closed(owned) is closed
    # Missing ownership evidence never reaches Temporal or counts as closed.
    unowned = SimpleNamespace(phaseResults={"owner": {"workflowId": "wf"}})
    described = list(temporal.described)
    assert await temporal_owner_has_closed(unowned) is None
    assert temporal.described == described


@pytest.mark.asyncio
@pytest.mark.parametrize("owner", ["continued_as_new", "missing_evidence"])
async def test_open_or_unproven_owner_keeps_its_binding_untouched(
    tmp_path, monkeypatch, owner
):
    from temporalio.client import WorkflowExecutionStatus

    from moonmind.omnigent.generic_host_janitor import temporal_owner_has_closed

    harness = await _closed_session(tmp_path)
    temporal = _Temporal(
        WorkflowExecutionStatus.CONTINUED_AS_NEW, WorkflowExecutionStatus.RUNNING
    )
    monkeypatch.setattr(
        "moonmind.workflows.temporal.client.get_temporal_client", temporal.client
    )

    async def owner_has_closed(binding):
        if owner == "missing_evidence":
            binding = binding.model_copy(update={"phaseResults": {}})
        return await temporal_owner_has_closed(binding)

    janitor = _janitor(harness, owner_has_closed=owner_has_closed)
    before = await harness.runtime_store.get(harness.binding_id)

    passes = [await janitor.run() for _ in range(2)]

    assert [summary["conflicts"] for summary in passes] == [1, 1]
    assert await harness.runtime_store.get(harness.binding_id) == before
    assert harness.events == []
    await harness.engine.dispose()


@pytest.mark.asyncio
async def test_cancelled_teardown_resumes_from_its_completed_cleanup(tmp_path):
    """Cancellation after canonical completion stops before the binding write."""

    harness = await _closed_session(tmp_path)
    janitor = _janitor(harness)
    release = harness.realizer._provider_leases.release_from_binding

    async def cancelled(_leases):
        raise asyncio.CancelledError

    harness.realizer._provider_leases.release_from_binding = cancelled
    with pytest.raises(asyncio.CancelledError):
        await harness.realizer.reconcile(harness.plan.planRef, harness.binding_id)
    interrupted = await harness.runtime_store.get(harness.binding_id)
    assert interrupted.state is RuntimeBindingState.cleanup_pending

    harness.realizer._provider_leases.release_from_binding = release
    summary = await janitor.run()

    assert summary["reconciled"] == 1
    assert (
        await harness.runtime_store.get(harness.binding_id)
    ).state is RuntimeBindingState.cleaned
    assert "host-cleaned" not in harness.events
    await harness.engine.dispose()


@pytest.mark.asyncio
async def test_unchanged_failure_code_is_not_rewritten():
    store = _AbandonedBindings()
    [binding] = await _abandoned(store, "blocked")
    recorded = await record_cleanup_failure(store, binding.bindingId, "BLOCKED")

    assert await record_cleanup_failure(store, binding.bindingId, "BLOCKED") is None
    assert await store.get(binding.bindingId) == recorded


# --- Stale bridge status after verified owner closure (#5663) ----------------


class _BridgeRows:
    """Bridge store double serving stale open rows and recording closures."""

    def __init__(self, *rows):
        self.rows = {row.bridge_session_id: row for row in rows}
        self.closed: list[tuple[str, str, dict]] = []

    async def list_stale_open_generic_sessions(
        self, *, updated_before, after="", limit=100
    ):
        return [
            row
            for key, row in sorted(
                self.rows.items(), key=lambda item: (item[0] <= after, item[0])
            )
            if row.status not in {"canceled", "failed"}
        ][:limit]

    async def reconcile_closed_owner(self, bridge_session_id, *, status, owner_closure):
        row = self.rows[bridge_session_id]
        if row.status in {"canceled", "failed", "completed", "timed_out"}:
            return False
        row.status = status
        self.closed.append((bridge_session_id, status, owner_closure))
        return True


def _bridge_row(name, *, host_lease_ref, run_id="run-1"):
    return SimpleNamespace(
        bridge_session_id=name,
        status="active",
        moonmind_workflow_id="workflow-1",
        moonmind_run_id=run_id,
        host_lease_ref=host_lease_ref,
    )


class _Leases(_NoLeases):
    def __init__(self, harness):
        self._leases = harness.host_leases

    async def get(self, lease_ref):
        return await self._leases.get(lease_ref)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("closure", "expected"),
    [("canceled", "canceled"), ("failed", "failed"), ("completed", "failed")],
)
async def test_closed_owner_bridge_status_is_reconciled_after_binding_cleanup(
    tmp_path, closure, expected
):
    harness = await _closed_session(tmp_path)
    binding = await harness.runtime_store.get(harness.binding_id)
    row = _bridge_row("bridge-1", host_lease_ref=binding.hostLeaseRef)
    bridge = _BridgeRows(row)
    janitor = _janitor(harness)
    janitor._host_leases = _Leases(harness)
    janitor._bridge_sessions = bridge
    calls = []

    async def bridge_owner_closure(observed):
        calls.append(observed.bridge_session_id)
        return closure

    janitor._bridge_owner_closure = bridge_owner_closure

    first = await janitor.run()
    second = await janitor.run()

    # The binding settles first; its bridge row closes in the same pass.
    assert first["reconciled"] == 1
    assert first["bridgeSessionsReconciled"] == 1
    assert bridge.closed == [
        (
            "bridge-1",
            expected,
            {"workflowId": "workflow-1", "runId": "run-1", "status": closure},
        )
    ]
    assert second["bridgeSessionsExamined"] == 0
    assert calls == ["bridge-1"]
    await harness.engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["open_owner", "recovery_pending", "other_execution", "unknown_lease"]
)
async def test_bridge_status_stays_open_without_verified_closure(tmp_path, case):
    harness = await _closed_session(tmp_path)
    binding = await harness.runtime_store.get(harness.binding_id)
    row = _bridge_row(
        "bridge-1",
        host_lease_ref=(
            "omnigent-host-lease:sha256:" + "f" * 64
            if case == "unknown_lease"
            else binding.hostLeaseRef
        ),
        run_id="run-2" if case == "other_execution" else "run-1",
    )
    bridge = _BridgeRows(row)

    async def owner_has_closed(_binding):
        # A pending recovery keeps the binding (and its bridge row) open.
        return None if case == "recovery_pending" else True

    janitor = _janitor(harness, owner_has_closed=owner_has_closed)
    janitor._host_leases = _Leases(harness)
    janitor._bridge_sessions = bridge

    async def bridge_owner_closure(_row):
        return None if case == "open_owner" else "canceled"

    janitor._bridge_owner_closure = bridge_owner_closure

    passes = [await janitor.run() for _ in range(2)]

    assert bridge.closed == []
    assert row.status == "active"
    assert all(summary["bridgeSessionsReconciled"] == 0 for summary in passes)
    assert all(summary["bridgeSessionsExamined"] == 1 for summary in passes)
    await harness.engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exact", "latest", "closure"),
    [
        ("CANCELED", "CANCELED", "canceled"),
        ("TERMINATED", "TERMINATED", "canceled"),
        ("FAILED", "FAILED", "failed"),
        ("CONTINUED_AS_NEW", "RUNNING", None),
        ("FAILED", "RUNNING", None),
        ("RUNNING", "RUNNING", None),
    ],
)
async def test_bridge_owner_closure_checks_exact_run_and_latest_execution(
    monkeypatch, exact, latest, closure
):
    from temporalio.client import WorkflowExecutionStatus

    from moonmind.omnigent.generic_host_janitor import (
        bridge_status_for_closure,
        temporal_bridge_owner_closure,
    )

    temporal = _Temporal(
        WorkflowExecutionStatus[exact], WorkflowExecutionStatus[latest]
    )
    monkeypatch.setattr(
        "moonmind.workflows.temporal.client.get_temporal_client", temporal.client
    )
    row = _bridge_row("bridge-1", host_lease_ref="lease")

    observed = await temporal_bridge_owner_closure(row)

    assert (observed and bridge_status_for_closure(observed)) == closure
    assert ("workflow-1", "run-1") in temporal.described
    unowned = _bridge_row("bridge-2", host_lease_ref="lease", run_id=None)
    described = list(temporal.described)
    assert await temporal_bridge_owner_closure(unowned) is None
    assert temporal.described == described


class _UnconfirmedDeletions:
    """Two sessions whose deletion was requested but never acknowledged."""

    def __init__(self, *, error=None):
        self.windows = []
        self._error = error

    async def list_stale_open_generic_sessions(self, **_kwargs):
        return []

    async def list_unconfirmed_session_deletions(self, *, requested_after):
        if self._error is not None:
            raise self._error
        self.windows.append(datetime.now(UTC) - requested_after)
        return ["sess-kept", "sess-unreachable", "sess-deleted"]


def _deletion_janitor(bridge_sessions, delete_session):
    return GenericOmnigentHostJanitor(
        host_leases=_NoLeases(),
        runtime_bindings=_AbandonedBindings(),
        realizer=SimpleNamespace(),
        bridge_sessions=bridge_sessions,
        delete_session=delete_session,
    )


@pytest.mark.asyncio
async def test_unconfirmed_session_deletions_are_settled_independently(caplog):
    bridge = _UnconfirmedDeletions()
    attempts = []

    async def delete_session(session_id):
        attempts.append(session_id)
        if session_id == "sess-kept":
            raise SessionDeletionRefused("session_changed_after_capture")
        if session_id == "sess-unreachable":
            raise ConnectionError("omnigent is restarting")

    with caplog.at_level("WARNING", logger=_JANITOR_LOGGER):
        summary = await _deletion_janitor(bridge, delete_session).run()

    assert attempts == ["sess-kept", "sess-unreachable", "sess-deleted"]
    assert summary["sessionDeletionsConfirmed"] == 1
    assert summary["sessionDeletionsRefused"] == 1
    assert summary["failures"] == [
        {"omnigentSessionId": "sess-unreachable", "reason": "ConnectionError"}
    ]
    # Only recent requests are retried, so an unreachable server cannot keep a
    # request alive forever.
    [window] = bridge.windows
    assert timedelta(hours=23) < window < timedelta(hours=25)


@pytest.mark.asyncio
async def test_unlisted_session_deletions_degrade_the_pass():
    async def delete_session(_session_id):
        raise AssertionError("nothing was listed")

    summary = await _deletion_janitor(
        _UnconfirmedDeletions(error=ConnectionError("database restarting")),
        delete_session,
    ).run()

    assert summary["failures"] == [
        {"stage": "sessionDeletions", "reason": "ConnectionError"}
    ]
