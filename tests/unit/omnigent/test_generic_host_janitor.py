"""Generic host janitor: per-binding budgets and visible failures.

MoonLadderStudios/MoonMind#5493: one slow binding cannot starve the rest of a
pass, a failed reconcile logs its original exception and leaves its code on the
binding, and a degraded pass is distinguishable from a clean one.
"""

from __future__ import annotations

import asyncio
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

_JANITOR_LOGGER = "moonmind.omnigent.generic_host_janitor"


class _NoLeases:
    async def list_recoverable(self, *, stale_before):
        return ()


async def _closed_owner(_binding):
    return True


class _AbandonedBindings(InMemoryStableRuntimeBindingStore):
    """Serve the created bindings, in order, as the stale inventory."""

    def __init__(self) -> None:
        super().__init__()
        self.abandoned: tuple = ()

    async def list_recoverable(self, *, stale_before):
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

    async def run(_self):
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
        degraded = await omnigent_activities.omnigent_oauth_host_janitor_activity({})
        after_degraded = janitor_outcomes()
    finally:
        control_plane_metrics.reset()

    assert after_clean == {"success": 1}
    assert after_degraded == {"success": 1, "failure": 1}
    assert degraded["status"] == "degraded"
