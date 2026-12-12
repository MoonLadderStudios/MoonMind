"""Run-boundary account-usage reads by the generic host realizer (#5632).

Every OAuth profile a step holds is read once as its host is about to launch
and once after the host is gone, before the lease is released, whatever way
the run ends. The realizer and its lifecycle ordering are production code; the
substrate below it is the in-memory harness of the N-way concurrency tests.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from moonmind.omnigent.provider_leases import AcquiredProviderLease
from moonmind.omnigent.realizers import generic_host
from moonmind.omnigent.runtime_bindings import (
    InMemoryStableRuntimeBindingStore,
    RuntimeBindingSessionAuthoritySink,
    RuntimeBindingState,
)
from moonmind.provider_profiles.lease_client import (
    CredentialLease,
    CredentialLeasePurpose,
)
from tests.unit.omnigent.test_cleanup_cancellation_preservation import _cleanup_realizer
from tests.unit.omnigent.test_cleanup_cancellation_preservation import (
    _request as _cleanup_request,
)
from tests.unit.omnigent.test_generic_plane_n_way_concurrency import (
    ZEN_PROFILE,
    _build_realizer,
    _ConcurrencyGate,
    _Faults,
    _InjectedHandoffFailure,
    _Machine,
    _request,
    _zen_plan,
)

pytestmark = pytest.mark.asyncio


def _observe(realizer: Any, *, capture: Any = None) -> list[tuple]:
    """Record credential preparation, host lifetime, usage reads and release."""

    events: list[tuple] = []
    leases, runtime = realizer._provider_leases, realizer._host_runtime
    materialize = realizer._credentials.materialize_all
    release_all, realize, cleanup = (
        leases.release_all,
        runtime.realize,
        runtime.cleanup,
    )

    async def recorded_release(items):
        events.append(("release", tuple(item.provider_lease_ref for item in items)))
        return await release_all(items)

    async def recorded_materialize(**kwargs):
        events.append(("materialize",))
        return await materialize(**kwargs)

    async def recorded_realize(**kwargs):
        events.append(("launch",))
        return await realize(**kwargs)

    async def recorded_cleanup(**kwargs):
        result = await cleanup(**kwargs)
        events.append(("host_removed",))
        return result

    async def recorded_capture(**kwargs):
        events.append(
            (
                "usage",
                kwargs["phase"],
                kwargs["profile_id"],
                kwargs["provider_lease_ref"],
                kwargs["credential_generation"],
            )
        )
        if capture is not None:
            return await capture(**kwargs)
        return {"status": "observed"}

    leases.release_all = recorded_release
    realizer._credentials.materialize_all = recorded_materialize
    runtime.realize = recorded_realize
    runtime.cleanup = recorded_cleanup
    realizer._account_usage_capture = recorded_capture
    return events


def _expected(run: str) -> list[tuple]:
    lease = f"provider-profile-lease:lease-{run}"
    return [
        ("usage", "session_start", ZEN_PROFILE, lease, 4),
        # Even a failed usage probe can leave Codex's installation_id at
        # 0644. Credential preparation restores 0600 for host attestation.
        ("materialize",),
        ("launch",),
        ("host_removed",),
        ("usage", "before_release", ZEN_PROFILE, lease, 4),
        ("release", (lease,)),
    ]


async def test_a_completed_run_reads_usage_as_it_starts_and_before_release() -> None:
    realizer = _build_realizer("done", _Machine(), admission=None)
    events = _observe(realizer)

    result = await realizer.execute(
        _request("done", workflow_owned=True), _zen_plan("done")
    )

    assert result.summary == "done-done"
    assert events == _expected("done")


async def test_a_failed_run_still_reads_usage_before_release() -> None:
    realizer = _build_realizer(
        "failed",
        _Machine(),
        admission=None,
        faults=_Faults(points={"failed": "event_streaming"}),
    )
    events = _observe(realizer)

    with pytest.raises(_InjectedHandoffFailure):
        await realizer.execute(
            _request("failed", workflow_owned=True), _zen_plan("failed")
        )

    assert events == _expected("failed")


async def test_a_cancelled_run_still_reads_usage_before_release() -> None:
    machine = _Machine()
    realizer = _build_realizer(
        "cancelled",
        machine,
        admission=None,
        # The session parks here until it is cancelled.
        gate=_ConcurrencyGate(2, timeout=30),
    )
    events = _observe(realizer)
    task = asyncio.create_task(
        realizer.execute(
            _request("cancelled", workflow_owned=True), _zen_plan("cancelled")
        )
    )
    async with asyncio.timeout(10):
        while not machine.sessions:
            await asyncio.sleep(0.01)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert events == _expected("cancelled")


async def test_a_failed_or_slow_usage_read_never_changes_the_run(monkeypatch) -> None:
    monkeypatch.setattr(generic_host, "_ACCOUNT_USAGE_CAPTURE_SECONDS", 0.05)

    async def broken(**kwargs):
        if kwargs["phase"] == "session_start":
            raise RuntimeError("usage store unavailable")
        await asyncio.sleep(10)

    realizer = _build_realizer("unread", _Machine(), admission=None)
    events = _observe(realizer, capture=broken)

    result = await realizer.execute(
        _request("unread", workflow_owned=True), _zen_plan("unread")
    )

    assert result.summary == "done-unread"
    assert events == _expected("unread")


def _lease(slot: str, profile: str, lease_id: str) -> AcquiredProviderLease:
    return AcquiredProviderLease(
        slot=slot,
        provider_profile_ref=profile,
        capacity_scope_ref=f"scope:{profile}",
        provider_lease_ref=f"provider-profile-lease:{lease_id}",
        credential_generation=3,
        lease=CredentialLease(
            profile_id=profile,
            runtime_id="claude_code" if profile.startswith("claude") else "codex_cli",
            lease_id=lease_id,
            owner_id="agent-run-1",
            purpose=CredentialLeasePurpose.EXECUTION_OMNIGENT,
        ),
    )


async def test_every_profile_a_run_holds_is_read_before_any_release() -> None:
    store = InMemoryStableRuntimeBindingStore()
    request = _cleanup_request(idempotency_key="multi-profile")
    binding = await store.create_initial(
        execution_plan_ref="omnigent-execution-plan:sha256:" + "a" * 64,
        idempotency_key=request.idempotency_key,
        provider_leases={},
    )
    sink = RuntimeBindingSessionAuthoritySink(store, binding)
    await sink.record_phase(
        "workspace", {"workspaceSpec": {"workspaceLocator": {"workspaceId": "ws-1"}}}
    )
    await sink.record_phase(
        "saved",
        {
            "checkpointRef": "artifact://saved-checkpoint",
            "archiveRef": "artifact://saved-candidate",
            "contentDigest": "sha256:" + "b" * 64,
        },
    )
    binding = await store.update(
        sink.binding.bindingId,
        expected_revision=sink.binding.revision,
        expected_fencing_generation=sink.binding.fencingGeneration,
        updates={"omnigentSessionId": "sess-1"},
    )
    order: list[str] = []
    calls = {
        key: 0
        for key in (
            "session_drain",
            "save",
            "prepared",
            "authorities",
            "credentials",
            "provider",
        )
    }
    realizer = _cleanup_realizer(store, order=order, calls=calls)
    reads: list[dict[str, Any]] = []

    async def capture(**kwargs):
        reads.append(kwargs)
        order.append("usage:" + kwargs["profile_id"])
        return {"status": "observed"}

    realizer._account_usage_capture = capture
    # Workflow-admitted capacity names every profile's lease after the one
    # workflow owner, so profiles share a lease reference.
    codex = _lease("primary-model", "codex-oauth", "agent-run-1")
    claude = _lease("reviewer-model", "claude-oauth", "agent-run-1")
    # A second slot on the same profile's lease is one profile use, read once.
    shared = _lease("helper-model", "codex-oauth", "agent-run-1")

    cleaned, _ = await realizer._cleanup(
        request=request,
        binding=binding,
        host_lease=None,
        host_context=None,
        prepared=None,
        credential_handles=(),
        acquired=(codex, claude, shared),
    )

    assert cleaned.state is RuntimeBindingState.cleaned
    assert [(read["profile_id"], read["phase"]) for read in reads] == [
        ("codex-oauth", "before_release"),
        ("claude-oauth", "before_release"),
    ]
    assert all(read["runtime_binding_ref"] == binding.bindingId for read in reads)
    assert order.index("usage:claude-oauth") < order.index("provider")
    assert order.index("credentials") < order.index("usage:codex-oauth")
