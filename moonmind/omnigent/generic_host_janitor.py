"""Recovery scanner for abandoned generic Omnigent host bindings.

Reconciles whether each abandoned binding's container exists and whether it
stopped, then drives ordinary cleanup of stopped or orphaned containers, host
leases, temporary credentials, and run-owned storage. A live container retains
its lifecycle ownership. Each binding gets its own time budget inside the pass
deadline, so one slow drain or workspace save cannot stop the rest of the pass.
A failure is logged with its original exception. A binding whose owner has
closed also gets the failure code, written within a short allowance so a
stalled store cannot hold up the pass. A bridge row still marked open after its
exact owner run closed, and after its binding is cleaned, is then given a
terminal status, so its journals expire through the ordinary artifact
lifecycle. A provider-session deletion that was requested but never confirmed is
finished for up to a day, by the same checks that first allowed it. The janitor
never reconciles whether a calculated machine resource budget is trustworthy:
there is no automatic resource accounting, only fixed per-container limits
enforced directly by Docker and the host-count admission in
``moonmind.omnigent.host_capacity``.
"""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Any

from moonmind.omnigent.runtime_bindings import (
    RuntimeBindingState,
    cleanup_failure_code,
    record_cleanup_failure,
)
from moonmind.omnigent.session_deletion import SessionDeletionRefused

logger = logging.getLogger(__name__)

_RUNTIME_BINDING_CONFLICT = "OMNIGENT_RUNTIME_BINDING_CONFLICT"
_WORKSPACE_SAVE_DEFERRED = "OMNIGENT_WORKSPACE_SAVE_DEFERRED"
_SESSION_DELETION_RETRY_WINDOW = timedelta(days=1)


async def temporal_owner_has_closed(binding):
    """Stale heartbeats are not authority to steal a paused/retrying run."""
    from temporalio.client import WorkflowExecutionStatus
    from moonmind.config.settings import settings
    from moonmind.workflows.temporal.client import get_temporal_client
    owner = (binding.phaseResults or {}).get("owner", {})
    if not all(owner.get(key) for key in ("namespace", "workflowId", "runId")):
        return None
    client = await get_temporal_client(settings.temporal.address, owner["namespace"])
    execution = await client.get_workflow_handle(owner["workflowId"], run_id=owner["runId"]).describe()
    if execution.status == WorkflowExecutionStatus.CONTINUED_AS_NEW:
        return None  # The successor, rather than this stale binding, owns recovery.
    return execution.status not in (None, WorkflowExecutionStatus.RUNNING)


# A closed owner never reported its turn's end, so its row cannot claim success.
_BRIDGE_STATUS_FOR_CLOSURE = {
    "canceled": "canceled",
    "terminated": "canceled",
    "timed_out": "timed_out",
    "failed": "failed",
    "completed": "failed",
}


def bridge_status_for_closure(closure: str) -> str:
    """Return the terminal bridge status for a verified owner closure."""

    return _BRIDGE_STATUS_FOR_CLOSURE[closure]


async def temporal_bridge_owner_closure(session) -> str | None:
    """Return how a bridge row's exact owner run closed, or ``None``.

    The exact run and the workflow's latest execution must both be closed: a
    continued-as-new run or an active successor may still own the row.
    """
    from temporalio.client import WorkflowExecutionStatus
    from moonmind.config.settings import settings
    from moonmind.workflows.temporal.client import get_temporal_client

    workflow_id = session.moonmind_workflow_id
    run_id = session.moonmind_run_id
    if not (workflow_id and run_id):
        return None
    client = await get_temporal_client(
        settings.temporal.address, settings.temporal.namespace
    )
    exact = await client.get_workflow_handle(workflow_id, run_id=run_id).describe()
    closure = str(getattr(exact.status, "name", "")).lower()
    if closure not in _BRIDGE_STATUS_FOR_CLOSURE:
        return None
    latest = await client.get_workflow_handle(workflow_id).describe()
    if latest.status in (
        None,
        WorkflowExecutionStatus.RUNNING,
        WorkflowExecutionStatus.CONTINUED_AS_NEW,
    ):
        return None
    return closure


async def list_profile_host_consumers(
    provider_profile_ref: str, *, runtime_bindings: Any, host_leases: Any
) -> list[Any]:
    """Read durable hosts that can still mount this Profile's credential home."""
    bindings = await runtime_bindings.list_recoverable(
        stale_before=datetime.now(UTC) + timedelta(days=1)
    )
    consumers = []
    for binding in bindings:
        if (
            not any(
                isinstance(lease, dict)
                and lease.get("providerProfileRef") == provider_profile_ref
                for lease in binding.providerLeases.values()
            )
            or not binding.hostLeaseRef
        ):
            continue
        host_lease = await host_leases.get(binding.hostLeaseRef)
        if host_lease is not None and host_lease.status != "cleaned":
            consumers.append(binding)
    return consumers


class GenericOmnigentHostJanitor:

    def __init__(
        self,
        *,
        host_leases: Any,
        runtime_bindings: Any,
        realizer: Any,
        stale_after_seconds: int = 300,
        owner_has_closed: Any = temporal_owner_has_closed,
        binding_budget_seconds: float = 120,
        pass_budget_seconds: float = 150,
        failure_record_budget_seconds: float = 10,
        bridge_sessions: Any = None,
        bridge_owner_closure: Any = temporal_bridge_owner_closure,
        delete_session: Any = None,
    ) -> None:
        self._host_leases = host_leases
        self._runtime_bindings = runtime_bindings
        self._realizer = realizer
        self._stale_after = stale_after_seconds
        self._owner_has_closed = owner_has_closed
        self._binding_budget = binding_budget_seconds
        self._pass_budget = pass_budget_seconds
        self._failure_record_budget = failure_record_budget_seconds
        self._bridge_sessions = bridge_sessions
        self._bridge_owner_closure = bridge_owner_closure
        self._delete_session = delete_session

    async def run(self) -> dict[str, Any]:
        deadline = asyncio.get_running_loop().time() + self._pass_budget
        stale_before = datetime.now(UTC) - timedelta(seconds=self._stale_after)
        failures: list[dict[str, str]] = []
        snapshots = []
        for name, repository in (
            ("runtimeBindings", self._runtime_bindings),
            ("hostLeases", self._host_leases),
        ):
            try:
                async with asyncio.timeout_at(deadline):
                    snapshot = await repository.list_recoverable(
                        stale_before=stale_before
                    )
            except Exception as exc:
                logger.warning(
                    "Generic host janitor could not list recoverable %s",
                    name,
                    exc_info=exc,
                )
                snapshot = []
                failures.append({"stage": name, "reason": cleanup_failure_code(exc)})
            snapshots.append(snapshot)
        bindings, leases = snapshots
        outcomes: Counter[str] = Counter()
        examined_bindings = {binding.bindingId for binding in bindings}
        work = [
            ({"runtimeBindingId": binding.bindingId}, binding.bindingId, binding)
            for binding in bindings
        ] + [
            ({"hostLeaseRef": lease.leaseRef}, lease.runtimeBindingId, None)
            for lease in leases
            if lease.runtimeBindingId not in examined_bindings
        ]
        for subject, binding_id, binding in work:
            outcome = await self._reconcile_one(
                subject, binding_id, binding, deadline=deadline
            )
            if isinstance(outcome, dict):
                failures.append(outcome)
            else:
                outcomes[outcome] += 1
        if outcomes["deferred"]:
            # Unreached bindings keep their stale heartbeat for the next pass.
            logger.warning(
                "Generic host janitor pass deadline deferred %d bindings",
                outcomes["deferred"],
            )
        bridge = await self._reconcile_bridge_sessions(
            stale_before, deadline=deadline, failures=failures
        )
        deletions = await self._finish_session_deletions(
            deadline=deadline, failures=failures
        )
        return {
            "examined": len(bindings) + len(leases),
            "runtimeBindingsExamined": len(bindings),
            "hostLeasesExamined": len(leases),
            "reconciled": outcomes["reconciled"],
            "conflicts": outcomes["conflict"],
            "deferred": outcomes["deferred"],
            "bridgeSessionsExamined": sum(bridge.values()),
            "bridgeSessionsReconciled": bridge["reconciled"],
            "bridgeSessionsBlocked": bridge["blocked"],
            "sessionDeletionsConfirmed": deletions["confirmed"],
            "sessionDeletionsRefused": deletions["refused"],
            "failures": failures,
        }

    async def _finish_session_deletions(
        self, *, deadline: float, failures: list[dict[str, str]]
    ) -> Counter[str]:
        """Settle requested deletions whose outcome was never confirmed."""

        outcomes: Counter[str] = Counter()
        if self._bridge_sessions is None or self._delete_session is None:
            return outcomes
        try:
            async with asyncio.timeout_at(deadline):
                session_ids = (
                    await self._bridge_sessions.list_unconfirmed_session_deletions(
                        requested_after=datetime.now(UTC)
                        - _SESSION_DELETION_RETRY_WINDOW
                    )
                )
        except Exception as exc:
            logger.warning(
                "Generic host janitor could not list unconfirmed session deletions",
                exc_info=exc,
            )
            failures.append(
                {"stage": "sessionDeletions", "reason": cleanup_failure_code(exc)}
            )
            return outcomes
        for session_id in session_ids:
            if asyncio.get_running_loop().time() >= deadline:
                break
            try:
                async with asyncio.timeout_at(deadline):
                    await self._delete_session(session_id)
            except SessionDeletionRefused as exc:
                # The provider copy is safe; only a new harvest can change this.
                logger.info(
                    "Generic host janitor kept session %s: %s", session_id, exc.reason
                )
                outcomes["refused"] += 1
            except Exception as exc:
                code = cleanup_failure_code(exc)
                logger.warning(
                    "Generic host janitor could not confirm deletion of session %s (%s)",
                    session_id,
                    code,
                    exc_info=exc,
                )
                failures.append({"omnigentSessionId": session_id, "reason": code})
            else:
                outcomes["confirmed"] += 1
        return outcomes

    async def _reconcile_bridge_sessions(
        self,
        stale_before: datetime,
        *,
        deadline: float,
        failures: list[dict[str, str]],
    ) -> Counter[str]:
        """End stale open bridge rows whose owner closure is verified."""

        outcomes: Counter[str] = Counter()
        if self._bridge_sessions is None:
            return outcomes
        after = ""
        while asyncio.get_running_loop().time() < deadline:
            try:
                async with asyncio.timeout_at(deadline):
                    rows = await self._bridge_sessions.list_stale_open_generic_sessions(
                        updated_before=stale_before, after=after
                    )
            except Exception as exc:
                logger.warning(
                    "Generic host janitor could not list stale bridge sessions",
                    exc_info=exc,
                )
                failures.append(
                    {"stage": "bridgeSessions", "reason": cleanup_failure_code(exc)}
                )
                break
            if not rows:
                break
            for row in rows:
                outcome = await self._reconcile_bridge_session(row, deadline=deadline)
                if isinstance(outcome, dict):
                    failures.append(outcome)
                    outcome = "failed"
                outcomes[outcome] += 1
            after = rows[-1].bridge_session_id
        return outcomes

    async def _reconcile_bridge_session(
        self, row: Any, *, deadline: float
    ) -> str | dict[str, str]:
        """Close one row only on exact owner, binding and closure evidence.

        Returns ``reconciled``, ``unchanged``, ``open`` (owner may still run),
        ``pending`` (binding recovery is unfinished), ``blocked`` (ownership
        evidence is missing or differs) or ``deferred``, or a failure entry.
        """

        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            return "deferred"
        try:
            async with asyncio.timeout(min(self._binding_budget, remaining)):
                closure = await self._bridge_owner_closure(row)
                if closure is None:
                    return "open"
                lease = await self._host_leases.get(row.host_lease_ref)
                binding = (
                    await self._runtime_bindings.get(lease.runtimeBindingId)
                    if lease is not None
                    else None
                )
                owner = ((binding.phaseResults or {}) if binding else {}).get(
                    "owner"
                ) or {}
                if binding is None or (
                    owner.get("workflowId"),
                    owner.get("runId"),
                ) != (row.moonmind_workflow_id, row.moonmind_run_id):
                    logger.warning(
                        "Generic host janitor kept bridge session %s open: its "
                        "runtime binding does not prove the same owner run",
                        row.bridge_session_id,
                    )
                    return "blocked"
                if binding.state is not RuntimeBindingState.cleaned:
                    return "pending"
                reconciled = await self._bridge_sessions.reconcile_closed_owner(
                    row.bridge_session_id,
                    status=bridge_status_for_closure(closure),
                    owner_closure={
                        "workflowId": row.moonmind_workflow_id,
                        "runId": row.moonmind_run_id,
                        "status": closure,
                    },
                )
        except Exception as exc:
            code = cleanup_failure_code(exc)
            logger.warning(
                "Generic host janitor could not reconcile bridge session %s (%s)",
                row.bridge_session_id,
                code,
                exc_info=exc,
            )
            return {"bridgeSessionId": row.bridge_session_id, "reason": code}
        return "reconciled" if reconciled else "unchanged"

    async def _reconcile_one(
        self,
        subject: dict[str, str],
        binding_id: str,
        binding: Any | None,
        *,
        deadline: float,
    ) -> str | dict[str, str]:
        """Reconcile one binding within its own budget.

        Returns ``reconciled``, ``conflict`` or ``deferred``, or the failure
        entry for the pass result.
        """

        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            return "deferred"
        owner_closed = False
        try:
            async with asyncio.timeout(min(self._binding_budget, remaining)):
                if binding is None:
                    binding = await self._runtime_bindings.get(binding_id)
                    if binding is None:
                        logger.warning(
                            "Generic host janitor found host lease %s without "
                            "its runtime binding %s",
                            subject.get("hostLeaseRef"),
                            binding_id,
                        )
                        return {**subject, "reason": "runtime_binding_missing"}
                if await self._owner_has_closed(binding) is not True:
                    return "conflict"
                owner_closed = True
                await self._realizer.reconcile(
                    binding.executionPlanRef, binding.bindingId
                )
        except Exception as exc:
            code = cleanup_failure_code(exc)
            if code == _RUNTIME_BINDING_CONFLICT:
                return "conflict"
            logger.warning(
                "Generic host janitor could not reconcile runtime binding %s (%s)",
                binding_id,
                code,
                exc_info=exc,
            )
            if owner_closed:
                # Only a closed owner's binding is the janitor's to write.
                await self._record_failure(binding_id, code, deadline=deadline)
            # A blocked recovery names its original cause and retained copy.
            return {**subject, "reason": code, **getattr(exc, "diagnostics", {})}
        return "reconciled"

    async def _record_failure(
        self, binding_id: str, code: str, *, deadline: float
    ) -> None:
        """Record a failure code within its own allowance inside the pass.

        A stalled binding store must not hold up the remaining bindings or the
        pass result, so an expired allowance leaves the code unrecorded. The
        failure itself is already logged and reported in the pass result.
        """

        remaining = deadline - asyncio.get_running_loop().time()
        if remaining > 0:
            try:
                async with asyncio.timeout(min(self._failure_record_budget, remaining)):
                    await record_cleanup_failure(
                        self._runtime_bindings, binding_id, code
                    )
                return
            except TimeoutError:
                pass
        logger.warning(
            "Generic host janitor could not record cleanup failure %s on "
            "runtime binding %s within its time budget",
            code,
            binding_id,
        )

    async def drain_profile(self, provider_profile_ref: str) -> dict[str, Any]:
        """Release generic hosts still bound to one Provider Profile.

        Credential maintenance calls this while holding the Profile's exclusive
        maintenance lease, so no execution can admit new work for it. A binding
        whose host lease is not cleaned can still mount the Profile's credential
        home read-write. Ordinary reconciliation releases it once its owning
        workflow has closed. An open owner keeps its lifecycle, so maintenance
        fails closed rather than mutating a home that host may still write.
        """
        from moonmind.omnigent.harness_platform.failures import (
            HarnessPlatformError,
            HarnessPlatformFailure,
        )

        bindings = await list_profile_host_consumers(
            provider_profile_ref,
            runtime_bindings=self._runtime_bindings,
            host_leases=self._host_leases,
        )
        drained = 0
        open_owners: list[str] = []
        for binding in bindings:
            if await self._owner_has_closed(binding) is not True:
                open_owners.append(binding.bindingId)
                continue
            try:
                await self._realizer.reconcile(
                    binding.executionPlanRef, binding.bindingId
                )
            except Exception as exc:
                # The host no longer mounts the credential home once only the
                # workspace save is deferred; recovery keeps retrying it.
                if cleanup_failure_code(exc) != _WORKSPACE_SAVE_DEFERRED:
                    raise
            drained += 1
        if open_owners:
            raise HarnessPlatformError(
                "generic hosts of an open workflow still hold this Provider "
                "Profile: " + ", ".join(open_owners),
                code=HarnessPlatformFailure.OMNIGENT_RUNTIME_BINDING_CONFLICT,
            )
        return {"drained": drained}


__all__ = [
    "GenericOmnigentHostJanitor",
    "bridge_status_for_closure",
    "list_profile_host_consumers",
    "temporal_bridge_owner_closure",
]
